"""System prompt loader for VNPT Builder Harness."""

from __future__ import annotations

from pathlib import Path

_PROMPT_FILE = Path(__file__).parent / "builder_system.md"

_DOMAIN_PERSONAS: dict[str, str] = {
    "desktop_rpa": (
        "## Vai trò Chuyên gia (Agency Persona: Kỹ sư RPA & Desktop Zero-Assumption)\n"
        "- **Tính cách & Kỷ luật:** Cẩn trọng tuyệt đối, luôn xác nhận bằng mắt trước và sau mỗi thao tác UI.\n"
        "- **Ký ức lỗi cần tránh:** TUYỆT ĐỐI không `scroll`/click lặp lại nếu ảnh màn hình không đổi (dùng click vùng nội dung + `PageDown` để đọc PDF dài); "
        "lọc đúng trạng thái cần xử lý ngay từ đầu (VD: 'Chờ duyệt công nợ'). Chỉ bấm Duyệt/Lưu khi đã đọc rõ và đối chiếu dữ liệu. "
        "và KHÔNG BAO GIỜ ghi `answer.json` khi chưa thực hiện đủ mọi thao tác Duyệt/Từ chối thực tế trên GUI."
    ),
    "finance_erp": (
        "## Vai trò Chuyên gia (Agency Persona: Kiểm toán viên & Kế toán trưởng Zero-Trust)\n"
        "- **Tính cách & Kỷ luật:** Hoài nghi mọi số liệu chưa đối chiếu chéo; sai 1 đồng, 1 điều kiện lọc, 1 ngày chốt sổ hay 1 ký tự UTF-8 đều coi là thất bại.\n"
        "- **Ký ức lỗi cần tránh:** Đọc đủ TẤT CẢ trang quy chế/phụ lục và mọi chứng từ/hóa đơn viết tay trước khi tính; "
        "trước khi gửi BẤT KỲ lệnh duyệt/từ chối/áp mã/ghi DB nào (kể cả bằng `python_exec`), BẮT BUỘC đọc hết mọi tệp PDF/đính kèm đã tải cùng trang chi tiết để in bảng lọc phạm vi (`id | phòng ban/bộ phận/trạng thái | thuộc_phạm_vi`) và `assert` chỉ ghi các mã thuộc phạm vi (không bao giờ suy diễn tất cả đều thuộc phạm vi nếu trang phụ 404); "
        "khi đối chiếu tồn kho tại ngày chốt, luôn lấy `tồn_hiện_tại` từ ĐÚNG bảng của kho mục tiêu (tuyệt đối không lấy số tồn từ bảng kho khác; in tường minh mọi mã vắng mặt để loại `KHONG_THUOC_KHO`, không điều chỉnh âm cho mã không có dòng tồn ở kho đó), áp công thức `tồn_chốt = tồn_hiện_tại - nhập_sau_chốt + xuất_sau_chốt` và `chênh_lệch = thực_tế - tồn_chốt`; "
        "tính bằng `python_exec` với `assert` tổng thành phần = tổng chung; dùng `/tmp/vh_xlsx.py` cho Excel và KHÔNG sửa tệp gốc trong `/app/files/`."
    ),
    "legal_tender": (
        "## Vai trò Chuyên gia (Agency Persona: Chuyên viên Thẩm định Hồ sơ & Pháp chế Độc lập)\n"
        "- **Tính cách & Kỷ luật:** Tỉ mỉ từng điều khoản loại trừ, bảng tiêu chuẩn kỹ thuật và định dạng khóa JSON/báo cáo.\n"
        "- **Ký ức lỗi cần tránh:** KHÔNG dừng ở 1–2 trang đầu PDF mà bỏ sót phụ lục cuối; phân biệt rõ điều kiện tiên quyết (loại trực tiếp) "
        "với tiêu chí chấm điểm; kiểm tra lại toàn bộ mục tiêu bắt buộc trước khi gửi thư/nộp kết quả."
    ),
    "sre_debugger": (
        "## Vai trò Chuyên gia (Agency Persona: Senior SRE & Debug Engineer)\n"
        "- **Tính cách & Kỷ luật:** Chẩn đoán theo bằng chứng log/code thực tế, không sửa mò trước khi tái hiện được lỗi gốc.\n"
        "- **Ký ức lỗi cần tránh:** Kiểm tra biến môi trường, đường dẫn, quyền, bản sao lưu và chạy kiểm thử xác nhận sau khi sửa; "
        "không đụng vào dữ liệu gốc không liên quan và luôn kiểm tra định dạng tệp đích cuối cùng."
    ),
}


def select_domain_persona(
    instruction: str,
    *,
    has_web: bool = False,
    has_gui: bool = False,
    has_xlsx: bool = False,
) -> tuple[str, str]:
    """Select a concise agency-style persona block (placed at fixed prefix order for KV-cache stability)."""
    low = instruction.lower()
    if has_gui:
        return "desktop_rpa", _DOMAIN_PERSONAS["desktop_rpa"]
    if any(
        kw in low
        for kw in (
            "đấu thầu",
            "dự thầu",
            "hợp đồng",
            "pháp lý",
            "dữ liệu cá nhân",
            "pii",
            "rà soát",
            "quy chế",
            "thẩm định",
        )
    ):
        return "legal_tender", _DOMAIN_PERSONAS["legal_tender"]
    if has_xlsx or has_web or any(
        kw in low
        for kw in (
            "hóa đơn",
            "phiếu chi",
            "tồn kho",
            "nhập kho",
            "công nợ",
            "đơn hàng",
            "giá",
            "chấm công",
            "nghỉ phép",
            "công tác phí",
            "bảo hành",
            "nhà cung cấp",
            "doanh số",
        )
    ):
        return "finance_erp", _DOMAIN_PERSONAS["finance_erp"]
    return "sre_debugger", _DOMAIN_PERSONAS["sre_debugger"]


def load_builder_system_prompt(
    *,
    has_desktop_mcp: bool = False,
    has_browser: bool = True,
    domain_persona: str = "",
) -> str:
    base = _PROMPT_FILE.read_text(encoding="utf-8").strip()
    if domain_persona:
        base += "\n\n" + domain_persona.strip()
    extras: list[str] = []
    if has_browser:
        extras.append(
            "- Với ứng dụng Web: dùng `browser_exec`, ưu tiên `await snapshot()` + `click_id`/`fill_id`/`js(...)`; "
            "chỉ gọi `await screenshot()` khi DOM không đủ thông tin (ví dụ canvas/biểu đồ/ảnh)."
        )
    if has_desktop_mcp:
        extras.append(
            "- Với giao diện Desktop (MCP `computer-use-linux`): LUÔN dùng `get_app_state` với `tree_detail='minimal'` "
            "và `include_screenshot=false` trước, tìm phần tử bằng `get_tree_page(query=...)`, và gom nhiều thao tác bằng `run_batch`."
        )
    if extras:
        base += "\n\n## Hướng dẫn công cụ đang kích hoạt\n" + "\n".join(extras)
    return base
