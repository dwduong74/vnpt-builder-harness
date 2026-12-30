"""Tests for v0.15.2 Part 2: Data-Driven Dynamic Tool Selection & Prompt Slimming."""

from __future__ import annotations

import importlib
import json
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from vnpt_harness.core.plan_state import TaskContract, UpdateTaskPlanTool
from vnpt_harness.core.probe import EnvironmentInfo
from vnpt_harness.core.task_state import TaskState
from vnpt_harness.llm.gateway import estimate_text_tokens
from vnpt_harness.tools.cpu_ocr import default_tessdata_dir
from vnpt_harness.tools.offline_documents import register_offline_tools
from vnpt_harness.tools.registry import ToolRegistry
from vnpt_harness.tools.remote_tools import (
    RemoteBashTool,
    RemoteBizHttpTool,
    RemotePythonTool,
    RemoteReadFileTool,
    RemoteUnifiedGuiTool,
    RemoteVerifyArtifactTool,
    RemoteWriteFileTool,
)

CORE_TOOLS = {
    "update_task_plan",
    "verify_artifact",
    "python_exec",
    "bash",
    "read_file",
    "write_file",
}

DEAD_WEIGHT_TOOLS = {
    "local_workflow",
    "doc_index",
    "doc_search",
    "doc_preview",
}

SAMPLE_VN_EXCEL_TASK = (
    "Đọc tệp bảng chấm công và bảng lương tháng 09/2026 tại `/app/files/bang_cong_luong.xlsx`. "
    "Áp dụng đúng quy tắc tính lương theo ngày công chuẩn (22 ngày), phụ cấp chức vụ, tăng ca ngày thường 150% "
    "và cuối tuần 200%, khấu trừ BHXH/BHYT/BHTN 10.5% trên lương đóng bảo hiểm và thuế TNCN theo biểu lũy tiến. "
    "Xuất bảng lương hoàn chỉnh vào `/app/output/bang_luong_t09.xlsx` (giữ nguyên định dạng và công thức tổng) "
    "và ghi tóm tắt JSON tại `/app/output/answer.json` gồm các khóa `tong_thuc_linh`, `so_nhan_vien`, `chi_tiet`. "
    "Không chỉnh sửa tệp gốc trong `/app/files/`."
)

SAMPLE_VN_EXCEL_PDF_TASK = (
    "Đọc quy chế tính công và lương tại `/app/files/quy_che_luong.pdf` và dữ liệu chấm công tại "
    "`/app/files/bang_cong_luong.xlsx`. Tính lương thực lĩnh cho từng nhân viên theo đúng quy chế, "
    "làm tròn đến hàng đồng, xuất kết quả vào `/app/output/bang_luong.xlsx` và `/app/output/answer.json` "
    "với các khóa `tong_thuc_linh`, `tong_thue_tncn`, `danh_sach`. Không sửa tệp trong `/app/files/`."
)


def _load_harbor_agent_module(monkeypatch: pytest.MonkeyPatch):
    """Import vnpt_harness.harbor_agent cleanly even when optional `harbor` isn't installed."""
    try:
        return importlib.import_module("vnpt_harness.harbor_agent")
    except ModuleNotFoundError as exc:
        if exc.name and not exc.name.startswith("harbor"):
            raise

    harbor_pkg = types.ModuleType("harbor")
    agents_pkg = types.ModuleType("harbor.agents")
    agents_base = types.ModuleType("harbor.agents.base")
    t2_pkg = types.ModuleType("harbor.agents.terminus_2")
    t2_mod = types.ModuleType("harbor.agents.terminus_2.terminus_2")
    env_pkg = types.ModuleType("harbor.environments")
    env_base = types.ModuleType("harbor.environments.base")
    models_pkg = types.ModuleType("harbor.models")
    models_agent = types.ModuleType("harbor.models.agent")
    models_ctx = types.ModuleType("harbor.models.agent.context")

    class _AgentCapabilities:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class _BaseAgent:
        def __init__(self, *args, **kwargs):
            pass

    class _Terminus2:
        MODEL_CONNECTION = object()

    class _BaseEnvironment:
        pass

    class _AgentContext:
        pass

    agents_base.AgentCapabilities = _AgentCapabilities
    agents_base.BaseAgent = _BaseAgent
    t2_mod.Terminus2 = _Terminus2
    env_base.BaseEnvironment = _BaseEnvironment
    models_ctx.AgentContext = _AgentContext

    for name, mod in (
        ("harbor", harbor_pkg),
        ("harbor.agents", agents_pkg),
        ("harbor.agents.base", agents_base),
        ("harbor.agents.terminus_2", t2_pkg),
        ("harbor.agents.terminus_2.terminus_2", t2_mod),
        ("harbor.environments", env_pkg),
        ("harbor.environments.base", env_base),
        ("harbor.models", models_pkg),
        ("harbor.models.agent", models_agent),
        ("harbor.models.agent.context", models_ctx),
    ):
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.delitem(sys.modules, "vnpt_harness.harbor_agent", raising=False)
    return importlib.import_module("vnpt_harness.harbor_agent")


def _build_profile_setup(
    ha: Any,
    *,
    instruction: str,
    probe_meta: Any,
    memory_docs: list[dict[str, Any]] | None = None,
    mail_attachments: int = 0,
    ocr_dir: Path | None = None,
    has_gui_ledger: bool = False,
) -> tuple[ToolRegistry, str, int]:
    """Assemble registry + system prompt for a container profile and estimate Turn-1 tokens."""
    env = SimpleNamespace()
    router = SimpleNamespace()
    state = TaskState(deadline=time.monotonic() + 300)
    if memory_docs:
        state.memory.ingest(
            {
                "documents": [
                    {
                        "path": d["path"],
                        "digest": d["digest"],
                        "type": d["type"],
                        "stamp": [1, 1],
                    }
                    for d in memory_docs
                ],
                "blobs": {d["digest"]: d["units"] for d in memory_docs},
            }
        )

    is_gui = probe_meta.gui_mode is not None
    has_web = probe_meta.has_session or bool(probe_meta.biz_hosts)
    registry = ToolRegistry()
    contract = TaskContract()
    registry.register(UpdateTaskPlanTool(contract))
    registry.register(RemoteVerifyArtifactTool(env))
    registry.register(RemotePythonTool(env, gui_mode=is_gui))
    registry.register(RemoteBashTool(env, gui_mode=is_gui))
    registry.register(RemoteReadFileTool(env))
    registry.register(RemoteWriteFileTool(env))

    if has_web:
        registry.register(RemoteBizHttpTool(env))
    if is_gui:
        registry.register(RemoteUnifiedGuiTool(env, mode=probe_meta.gui_mode, display=probe_meta.gui_display))

    ha._register_dynamic_document_tools(
        registry,
        env,
        router=router,
        state=state,
        probe_meta=probe_meta,
        has_web=has_web,
        is_gui_task=is_gui,
        ocr_dir=ocr_dir,
        b2b_config=None,
        mail_attachments=mail_attachments,
    )

    reg_names = {s.name for s in registry.list_specs()}
    _, sys_prompt = ha._build_harbor_system_prompt(
        instruction,
        probe_meta,
        reg_names,
        has_web=has_web,
        has_gui_ledger=has_gui_ledger,
    )

    env_info = EnvironmentInfo(
        os_name="Linux (Track 2 Docker)",
        cwd="/app",
        has_display=is_gui,
        display_value=probe_meta.gui_display if is_gui else "",
        has_computer_use_linux=False,
        has_chromium=False,
        output_dir_exists=True,
        output_dir_path="/app/output",
        top_level_files=["files/bang_cong_luong.xlsx"],
        listening_ports=[8080] if has_web else [],
        available_tools=["python3", "py_pkgs:stdlib_only + /tmp/vh_xlsx.py"],
    )
    turn1_user = f"{env_info.to_prompt_block()}\n\n[YÊU CẦU NHIỆM VỤ]\n{instruction}"
    wire_tools = [s.to_openai_tool() for s in registry.list_specs()]
    turn1_tokens = (
        32
        + estimate_text_tokens(sys_prompt)
        + estimate_text_tokens(json.dumps(wire_tools, ensure_ascii=False))
        + 12
        + estimate_text_tokens(turn1_user)
    )
    state.memory.db.close()
    return registry, sys_prompt, turn1_tokens


def test_turn0_probe_script_compiles_and_extracts_pdf_and_office_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    ha = _load_harbor_agent_module(monkeypatch)
    compile(ha._TURN0_PROBE_SCRIPT, "turn0_probe_script", "exec")
    assert "'pdf_count'" in ha._TURN0_PROBE_SCRIPT
    assert "'office_doc_count'" in ha._TURN0_PROBE_SCRIPT


@pytest.mark.asyncio
async def test_probe_remote_container_populates_pdf_and_office_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    ha = _load_harbor_agent_module(monkeypatch)

    class _MockEnv:
        async def upload_file(self, *, source_path, target_path):
            pass

        async def exec(self, *, command, timeout_sec):
            return SimpleNamespace(
                return_code=0,
                stdout=json.dumps(
                    {
                        "files": ["files/a.pdf", "files/b.docx", "files/c.xlsx"],
                        "has_output": True,
                        "has_session": False,
                        "biz_hosts": [],
                        "web_routes": [],
                        "gui_mode": None,
                        "gui_display": ":99",
                        "has_xlsx": True,
                        "img_count": 0,
                        "pdf_count": 2,
                        "office_doc_count": 1,
                        "has_vh_xlsx": True,
                        "tools": ["python3"],
                        "py_pkgs": [],
                    }
                ),
                stderr="",
            )

    _, meta = await ha._probe_remote_container(_MockEnv(), skip_xlsx_upload=True)
    assert meta.probe_ok is True
    assert meta.pdf_count == 2
    assert meta.office_doc_count == 1
    assert meta.has_xlsx_files is True


def test_builder_system_prompt_is_slim_and_tool_agnostic() -> None:
    prompt_path = Path(__file__).resolve().parent.parent / "src" / "vnpt_harness" / "prompts" / "builder_system.md"
    raw = prompt_path.read_text(encoding="utf-8")
    assert 2_200 <= len(raw) <= 3_400, f"Unexpected builder_system.md length: {len(raw)}"
    for forbidden in (
        "local_workflow",
        "doc_index",
        "doc_search",
        "doc_preview",
        "doc_catalog",
        "doc_ocr",
        "doc_table",
        "doc_crop",
        "batch_vision_read",
        "view_image",
        "inspect_document",
        "biz_http",
        "desktop_gui",
    ):
        assert forbidden not in raw, f"builder_system.md should not mention optional tool {forbidden!r}"


def test_register_offline_tools_filtering_preserves_backward_compatibility() -> None:
    tdir = default_tessdata_dir()
    # Default call: registers all offline tools (100% backward compatible)
    reg_all = ToolRegistry()
    register_offline_tools(reg_all, SimpleNamespace(), ocr_dir=tdir)
    all_names = {s.name for s in reg_all.list_specs()}
    assert {"doc_index", "doc_search", "doc_preview", "doc_catalog", "doc_crop", "doc_table"} <= all_names
    if tdir is not None:
        assert "doc_ocr" in all_names

    # Lean filtered call: skip index/search/preview and catalog, keep visual/OCR
    reg_vis = ToolRegistry()
    register_offline_tools(
        reg_vis,
        SimpleNamespace(),
        ocr_dir=tdir,
        include_index=False,
        include_catalog=False,
        include_visual_tools=True,
    )
    vis_names = {s.name for s in reg_vis.list_specs()}
    assert not (vis_names & DEAD_WEIGHT_TOOLS)
    assert "doc_catalog" not in vis_names
    assert {"doc_crop", "doc_table"} <= vis_names
    if tdir is not None:
        assert "doc_ocr" in vis_names


def test_profile_1_pure_excel_registers_6_core_tools_and_under_5000_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ha = _load_harbor_agent_module(monkeypatch)
    meta = ha._RemoteProbeMeta(
        probe_ok=True,
        has_xlsx_files=True,
        has_vh_xlsx=True,
        pdf_count=0,
        image_file_count=0,
        office_doc_count=0,
        has_session=False,
        biz_hosts=[],
        gui_mode=None,
    )
    registry, sys_prompt, turn1_tokens = _build_profile_setup(
        ha,
        instruction=SAMPLE_VN_EXCEL_TASK,
        probe_meta=meta,
        ocr_dir=default_tessdata_dir(),
    )

    names = {s.name for s in registry.list_specs()}
    assert names == CORE_TOOLS
    assert len(names) == 6
    for banned in (
        "doc_ocr",
        "doc_table",
        "doc_crop",
        "doc_catalog",
        "doc_index",
        "doc_search",
        "doc_preview",
        "local_workflow",
        "inspect_document",
        "view_image",
        "batch_vision_read",
        "biz_http",
        "desktop_gui",
    ):
        assert banned not in sys_prompt, f"Pure Excel prompt leaked unregistered tool {banned!r}"
    assert "/tmp/vh_xlsx.py" in sys_prompt
    assert "ghi và đọc lại sớm" in sys_prompt
    assert turn1_tokens < 5_000, f"Pure Excel Turn-1 tokens={turn1_tokens} must be < 5000"


def test_profile_2_excel_plus_clean_text_pdf_registers_7_tools_and_under_5000_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ha = _load_harbor_agent_module(monkeypatch)
    meta = ha._RemoteProbeMeta(
        probe_ok=True,
        has_xlsx_files=True,
        has_vh_xlsx=True,
        pdf_count=1,
        image_file_count=0,
        office_doc_count=0,
        has_session=False,
        biz_hosts=[],
        gui_mode=None,
    )
    clean_pdf_docs = [
        {
            "path": "/app/files/quy_che_luong.pdf",
            "digest": "cleanpdf0001",
            "type": "pdf",
            "units": [
                ("p1", "Điều 1: Quy chế chấm công và tính lương áp dụng cho toàn công ty năm 2026.", 0),
                ("p2", "Điều 2: Ngày công chuẩn là 22 ngày/tháng. Tăng ca ngày thường hưởng 150%.", 0),
            ],
        }
    ]
    registry, sys_prompt, turn1_tokens = _build_profile_setup(
        ha,
        instruction=SAMPLE_VN_EXCEL_PDF_TASK,
        probe_meta=meta,
        memory_docs=clean_pdf_docs,
        ocr_dir=default_tessdata_dir(),
    )

    names = {s.name for s in registry.list_specs()}
    assert names == CORE_TOOLS | {"inspect_document"}
    assert len(names) == 7
    assert "inspect_document" in sys_prompt
    assert "/tmp/vh_xlsx.py" in sys_prompt
    for banned in (
        "doc_ocr",
        "doc_table",
        "doc_crop",
        "doc_catalog",
        "doc_index",
        "doc_search",
        "doc_preview",
        "local_workflow",
        "view_image",
        "batch_vision_read",
        "biz_http",
        "desktop_gui",
    ):
        assert banned not in sys_prompt, f"Excel+TextPDF prompt leaked unregistered tool {banned!r}"
    assert turn1_tokens < 5_000, f"Excel+TextPDF Turn-1 tokens={turn1_tokens} must be < 5000"


@pytest.mark.parametrize("case", ["images_4", "scanned_pdf"])
def test_profile_3_d4_scanned_ocr_registers_visual_ocr_without_dead_weight(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    ha = _load_harbor_agent_module(monkeypatch)
    tdir = default_tessdata_dir()
    assert tdir is not None

    if case == "images_4":
        meta = ha._RemoteProbeMeta(probe_ok=True, image_file_count=4, pdf_count=0)
        docs = None
    else:
        meta = ha._RemoteProbeMeta(probe_ok=True, image_file_count=0, pdf_count=1)
        docs = [
            {
                "path": "/app/files/hoa_don_scan.pdf",
                "digest": "scanpdf0001",
                "type": "pdf",
                "units": [("p1", "", 0)],  # <40 chars -> check_visual=['p1']
            }
        ]

    registry, sys_prompt, _ = _build_profile_setup(
        ha,
        instruction="Đọc hóa đơn scan và xuất /app/output/answer.json.",
        probe_meta=meta,
        memory_docs=docs,
        ocr_dir=tdir,
    )

    names = {s.name for s in registry.list_specs()}
    expected = CORE_TOOLS | {"inspect_document", "view_image", "batch_vision_read", "doc_ocr", "doc_table", "doc_crop"}
    assert names == expected
    assert not (names & DEAD_WEIGHT_TOOLS)
    assert "doc_catalog" not in names
    assert "Tesseract >=90" in sys_prompt and "RapidOCR >=93" in sys_prompt
    for banned in ("local_workflow", "doc_index", "doc_search", "doc_preview", "doc_catalog"):
        assert banned not in sys_prompt


def test_profile_4_multidoc_ho_so_registers_doc_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    ha = _load_harbor_agent_module(monkeypatch)
    tdir = default_tessdata_dir()
    meta = ha._RemoteProbeMeta(probe_ok=True, pdf_count=10, image_file_count=0)
    docs = [
        {
            "path": f"/app/ho_so/doc_{i:02d}.pdf",
            "digest": f"hoso{i:04d}",
            "type": "pdf",
            "units": [("p1", "", 0)],
        }
        for i in range(10)
    ]
    registry, sys_prompt, _ = _build_profile_setup(
        ha,
        instruction="Rà soát 10 hồ sơ PDF trong /app/ho_so/ và xuất /app/output/answer.json.",
        probe_meta=meta,
        memory_docs=docs,
        ocr_dir=tdir,
    )
    names = {s.name for s in registry.list_specs()}
    assert "doc_catalog" in names
    assert "doc_catalog" in sys_prompt
    assert not (names & DEAD_WEIGHT_TOOLS)

    # Also verify mail_attachments >= 6 triggers doc_catalog on web/mail tasks
    web_meta = ha._RemoteProbeMeta(probe_ok=True, has_session=True, biz_hosts=["mail.local"])
    reg_mail, _, _ = _build_profile_setup(
        ha,
        instruction="Đọc hộp thư trên http://mail.local:8080/ và xử lý đính kèm.",
        probe_meta=web_meta,
        mail_attachments=7,
        ocr_dir=tdir,
    )
    assert "doc_catalog" in {s.name for s in reg_mail.list_specs()}


def test_profile_5_web_mail_b2b_keeps_biz_http_and_visual_ocr_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    ha = _load_harbor_agent_module(monkeypatch)
    tdir = default_tessdata_dir()
    assert tdir is not None
    meta = ha._RemoteProbeMeta(
        probe_ok=True,
        has_session=True,
        biz_hosts=["shop.local", "mail.local"],
        web_routes=["LANDING:http://shop.local:8080/", "http://mail.local:8080/inbox"],
        pdf_count=0,
        image_file_count=0,
    )
    registry, sys_prompt, _ = _build_profile_setup(
        ha,
        instruction="Đọc đơn hàng từ hộp thư http://mail.local:8080/ và cập nhật lên http://shop.local:8080/admin.",
        probe_meta=meta,
        ocr_dir=tdir,
    )
    names = {s.name for s in registry.list_specs()}
    assert {
        "biz_http",
        "inspect_document",
        "view_image",
        "batch_vision_read",
        "doc_ocr",
        "doc_table",
        "doc_crop",
    } <= names
    assert not (names & DEAD_WEIGHT_TOOLS)
    assert "biz_http" in sys_prompt
    assert "urllib.request" in sys_prompt
    for banned in ("local_workflow", "doc_index", "doc_search", "doc_preview", "desktop_gui"):
        assert banned not in sys_prompt


@pytest.mark.parametrize("gui_mode", ["x11_99", "http_8000"])
def test_profile_6_gui_task_registers_desktop_gui_without_ocr_or_web_bloat(
    monkeypatch: pytest.MonkeyPatch,
    gui_mode: str,
) -> None:
    ha = _load_harbor_agent_module(monkeypatch)
    meta = ha._RemoteProbeMeta(
        probe_ok=True,
        gui_mode=gui_mode,
        gui_display=":99",
        pdf_count=0,
        image_file_count=0,
    )
    registry, sys_prompt, _ = _build_profile_setup(
        ha,
        instruction="Mở phần mềm trên desktop, kiểm tra quy chế và duyệt phiếu chi.",
        probe_meta=meta,
        ocr_dir=default_tessdata_dir(),
    )
    names = {s.name for s in registry.list_specs()}
    assert names == CORE_TOOLS | {"desktop_gui"}
    assert "desktop_gui" in sys_prompt
    assert "/tmp/gui_notes.json" in sys_prompt
    if gui_mode == "x11_99":
        assert "maximize_window" in sys_prompt
    for banned in (
        "doc_ocr",
        "doc_table",
        "doc_crop",
        "doc_catalog",
        "doc_index",
        "doc_search",
        "doc_preview",
        "local_workflow",
        "batch_vision_read",
        "view_image",
        "inspect_document",
        "biz_http",
    ):
        assert banned not in sys_prompt, f"GUI prompt leaked unregistered tool {banned!r}"

    # GUI task WITH a local PDF and local image adds ONLY inspect_document & view_image
    meta_with_docs = ha._RemoteProbeMeta(
        probe_ok=True,
        gui_mode=gui_mode,
        gui_display=":99",
        pdf_count=1,
        image_file_count=1,
    )
    reg_docs, _, _ = _build_profile_setup(
        ha,
        instruction="Đọc quy chế PDF và thao tác trên desktop.",
        probe_meta=meta_with_docs,
        ocr_dir=default_tessdata_dir(),
    )
    assert {s.name for s in reg_docs.list_specs()} == CORE_TOOLS | {"desktop_gui", "inspect_document", "view_image"}
