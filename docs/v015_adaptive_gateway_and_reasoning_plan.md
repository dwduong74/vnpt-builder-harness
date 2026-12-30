# Kế hoạch Nâng cấp `vnpt-builder-harness` v0.15.0 — Gateway Thích ứng, Bật/Tắt Suy luận theo API v1.2 & Circuit Breaker

> **Ngày lập kế hoạch:** `2026-12-26 09:30 GMT+7`  
> **Trạng thái hiện tại:** Đang chờ **`b0006` (`v0.14.4`)** hoàn tất tự nhiên (`72/100` task xong, `0` exception, `0` lỗi 429, `15,08M / 150M` token — **KHÔNG** can thiệp hay đồng bộ sang `track2-kit/kit/vnpt_harness` cho tới khi `b0006` kết thúc và đóng gói xong).  
> **Mục tiêu `v0.15.0`:** Xóa bỏ hoàn toàn hiện tượng lãng phí `100–130s/lượt` do timeout cứng `stream 45s + non-stream 55s` và bật suy luận liên tục trên các bước thường — hướng tới chạy **`b0007`** không timeout oan trên cả 6 miền `D1–D6`.

---

## 1. Bằng chứng Định lượng từ `b0006` (`72/100` task, `902` lượt gọi thật)

### 1.1. Tổng hợp Kết quả theo Miền (`b0006` tại mốc `72/100`)

| Miền | Đã xong | `completed` (`verified_pass`) | `timeout` | Ghi chú thực tế |
|---|---:|---:|---:|---|
| `D1` (Kho/Giá/Phiếu chi) | 17/17 | 5 | 10 | Bị ảnh hưởng nặng khung `00:30–05:00` khi gateway `v-pro` chậm |
| `D2` (Excel/Bảng lương) | 17/17 | 9 | 8 | Nhiều bài đã qua `verify_artifact` (`bang_luong.xlsx`, `data.xlsx`) nhưng mất `330s` cho 3 lượt retry rồi hết giờ ở Critic |
| `D3` (Hệ thống/PII/Log) | 17/17 | 8 | 7 | `ra-soat-du-lieu-ca-nhan.s0100` mất `131s` lãng phí ngay trên 1 lượt T7 |
| **`D4` (Chứng từ/OCR)** | **16/16** | **15 (93,8%)** | **1** | **CPU OCR chính thức (`Tesseract 5 LSTM` + `RapidOCR` + `doc_table`) phát huy hiệu quả vượt trội** |
| `D5` (Đối chiếu/B2B) | 5/16 | 0 | 4 | Bài nhiều bước (15–25 lượt) cực nhạy khi bị mất `2–3` lượt × `100s` do timeout |
| **Tổng (`72` bài)** | **72** | **37** | **30** | **`0` exception · `0` HTTP 429 · Tổng thời gian lãng phí cho retry/chờ = `8.601s` (`143,4` phút = `2,4` giờ!)** |

### 1.2. Phân bố Độ trễ & Sự kiện Gateway Thật trên `902` Lượt

| Model | Số lượt hoàn tất | `min` | `p50` | `p90` | `p95` | `max` | Lượt `> 40s` |
|---|---:|---:|---:|---:|---:|---:|---:|
| `v-pro` | 850 | 2,0s | 15,3s | 28,7s | **36,3s** | **61,0s** | 34 |
| `v-swift` | 52 | 3,5s | 13,8s | 23,2s | 29,1s | 36,5s | 0 |

- **Sự kiện lỗi log `b0006` (`task-2029.log`):**
  - `stream_timeout (45s)`: **`104` lần**
  - `nonstream_timeout (55s)`: **`55` lần**
  - `pro_fallback -> v-swift`: **`22` lần**
  - `http_429 / RateLimitError`: **`0` lần** *(chứng minh `MinuteBudget` 6:5:4 hoạt động chính xác 100%)*

### 1.3. Đối chiếu Trực tiếp Tài liệu Chính thức BTC (`API v1.2`) & Giải đáp BTC (`26/12/2026`)

1. **Mục 3.2 (tr.4), 3.5 (tr.8), 3.6 (tr.9), 4.1 (tr.11) — `stream`:**
   - `stream` mặc định là **`false`**. Toàn bộ ví dụ chuẩn Harness (vòng lặp `tool_calls` và `AsyncOpenAI` trong `run()`) đều dùng **non-streaming**.
   - Việc `gateway.py` mặc định `stream=True` với trần cứng `45s` nằm sát đuôi bình thường của `v-pro` (`p95 = 36,3s–40,2s`, `max = 61,0s`) khiến hàng chục yêu cầu đang chạy bình thường bị cắt ngang ở giây 45, hủy bỏ toàn bộ 45s suy luận rồi chạy lại non-streaming ở 55s (đốt `100s–113s` trên 1 lượt duy nhất!).
2. **Giải đáp BTC về Token khi Hủy Request / Dừng Stream (Tác động cực lớn Vòng 2):**
   - BTC xác nhận chính thức: *"Request đã được gửi tới gateway và được gateway xử lý thành công vẫn được tính đầy đủ số token vào điểm hiệu quả sử dụng tài nguyên, kể cả khi Harness chủ động hủy request trước khi nhận phản hồi hoặc dừng stream giữa chừng."*
   - **Hệ quả trực tiếp:** `159` lần cắt cứng ở `45s`/`55s` trong `b0006` không chỉ đốt mất `2,4` giờ chạy mà ở Vòng 2 Private còn bị **tính đủ `4×` trọng số token `V Pro` cho mọi request đã hoàn tất phía gateway sau khi client tự hủy** — vừa mất điểm thời gian/ổn định `3/3`, vừa mất nặng điểm hiệu suất token `E = c_min / c`!
3. **Mục 3.1 (tr.3), 3.2 (tr.4), 3.3 (tr.6–7) — Chế độ suy luận & Tham số lấy mẫu:**
   - Suy luận **mặc định TẮT** trên cả 3 model (`V Pro` bỏ trống `reasoning_effort`; `V Swift/Flash` `enable_thinking=false`).
   - BTC khuyến nghị rõ chỉ bật suy luận cho yêu cầu thực sự khó vì bật suy luận làm tăng mạnh độ trễ và token.
   - Tham số tham khảo API v1.2: khi bật suy luận `temperature=1.0, top_p=0.95`; khi tắt suy luận `temperature=0.7, top_p=0.8` (với tool-calling cần chính xác có thể cấu hình riêng qua `HarnessConfig`, không ép cứng).
4. **Mục 4.2 (tr.11–12) — Timeout & Xử lý lỗi theo tải hệ thống:**
   - BTC nhấn mạnh *"Thời gian phản hồi thay đổi theo tải của hệ thống"*, không dùng timeout mặc định 10 phút hay `120s × 2 retry`, cần bắt `openai.APIError` để chờ hợp lý, rút gọn ngữ cảnh hoặc đổi model.
5. **Giải đáp BTC về `setup()` (360s riêng), GUI & OCR Câu 24:**
   - **`setup()` có ngân sách riêng `360s` (không trừ vào `600s` của `run()`):** chỉ dùng để chuẩn bị công cụ tĩnh, **tuyệt đối không gọi mô hình và không đọc/xử lý nội dung task**.
   - **Hết giờ vẫn chấm trạng thái thực tế:** ưu tiên ghi dần kết quả đã xác minh vào `/app/output/` sớm thay vì giữ tới lượt cuối.
   - **GUI (`DISPLAY=:99` & `gui.local:8000`):** được phép dùng `xdotool` (chuột, phím, phóng to/di chuyển/đọc tên cửa sổ) + `import` qua `environment.exec`, chỉ lấy dữ liệu phần mềm từ ảnh chụp màn hình; được phép gọi `GET /v1/status` trên `gui.local:8000`.
   - **OCR Câu 24:** bắt buộc dùng **nguyên bản trọng số nguồn mở công bố trước `22/12/2026`** (không tự huấn luyện/fine-tune — `tesserocr` + `vie.traineddata` và `rapidocr-onnxruntime` hiện tại tuân thủ 100%); **được phép dùng `confidence score` của OCR để định tuyến giữa `V Flash` (`×1`) và `V Pro` (`×4`)**.

---

## 2. Thiết kế Chi tiết Bản Nâng cấp `v0.15.0`

### Kiến trúc 5 Trụ cột Cải tiến (Không fix cứng theo cảm tính)

```mermaid
flowchart TD
    REQ["Orchestrator Turn Request"] --> RP["1. Adaptive Reasoning Policy (API v1.2 Sec 3.3)"]
    RP -->|"Bước thường (verify, write, tool đơn giản)"| OFF["V Pro: reasoning_effort=None (tắt suy luận)"]
    RP -->|"Bước khó (Turn 1, lỗi, ảnh phức tạp, stall, Critic)"| ON["V Pro: reasoning_effort=medium/low"]

    OFF --> CB["2. Pro Stall Circuit Breaker"]
    ON --> CB
    CB -->|"Pro vừa timeout liên tiếp >= 2 lần trong phiên"| SW["Tạm định tuyến bước thường sang V Swift (cooldown 2 lượt / 90s)"]
    CB -->|"Pro khỏe mạnh"| AD["3. Adaptive Timeout Engine (Rolling p95 + Remaining Budget)"]

    AD --> GW["4. Default Non-Streaming (stream=False) + Optional Stream Diagnostics"]
    GW --> TEL["5. Rich GatewayTelemetry (TTFT, mode, attempt_ms, p95, error_type)"]
```

### Trụ cột 1 — Non-Streaming Mặc định & Đo Telemetry Chi tiết (`llm/gateway.py`, `llm/telemetry.py`, `config.py`)

- **Cấu hình chuẩn API v1.2 (`config.py`):**
  - Thêm `gateway_stream: bool = False` (đọc từ `VNPT_GATEWAY_STREAM`, mặc định `"false"` theo đúng Mục 3.2/3.5/4.1 API v1.2).
  - Thêm `pro_routine_effort: str = "off"` (chấp nhận `"off" | "none" | "low" | "medium"`, mặc định `"off"` → truyền `reasoning_effort=None` để tắt suy luận ở bước thường).
  - Giữ `pro_deep_effort: str = "medium"` cho các bước khó.
  - Thêm cấu hình sampling theo chế độ suy luận (tùy chọn bật qua env để dễ kiểm thử A/B, mặc định vẫn bảo toàn ổn định tool-calling).
- **Mở rộng `GatewayTelemetry` (`llm/telemetry.py`) — chỉ lưu số liệu tổng hợp, không lưu prompt/header:**
  - `latencies_by_tier: dict[str, list[float]]` (cửa sổ trượt 30 lượt gần nhất phục vụ tính `p50`/`p95` sống).
  - `stream_timeouts: int`, `nonstream_timeouts: int`, `ttft_ms_samples: list[float]`, `max_chunk_gap_ms: float`.
  - Ghi các trường chẩn đoán (`mode`, `reasoning_effort`, `attempt_count`, `eff_timeout_s`, `ttft_ms`, `quota_wait_ms`) vào sự kiện `llm_turn` và `run_end` trong `harness_trace.jsonl`.
- **Chế độ chẩn đoán `stream=True` (nếu bật để đo):** Tách riêng **TTFT timeout** (chờ header/chunk đầu) khỏi **inter-chunk idle timeout** (khoảng trống giữa 2 chunk đang sinh) để phân biệt dứt khoát giữa *"treo kết nối từ đầu"* và *"model đang sinh token dài hợp lệ"*.

### Trụ cột 2 — Bật/Tắt Suy luận Thông minh theo Mục 3.3 API v1.2 (`llm/router.py`, `core/loop.py`)

| Loại lượt gọi | Model | `reasoning_effort` / `enable_thinking` | `max_tokens` | Lý do |
|---|---|---|---|---|
| **Turn 1** (đọc đề, lập kế hoạch & `TaskContract`) | `V Pro` | `pro_deep_effort` (`"medium"`) | `12.288` | Quyết định chiến lược cả bài |
| **Lỗi liên tiếp (`>= 1`), `semantic_stall`, `critic_failed`, `truncation`** | `V Pro` | `pro_deep_effort` (`"medium"`) | `12.288` | Phục hồi & gỡ lỗi sâu |
| **Có ảnh phức tạp** (GUI, ảnh scan chưa rõ, `view_image`, `doc_crop`) | `V Pro` | `"low"` (hoặc `"medium"` nếu kèm lỗi) | `8.192–12.288` | Phân tích thị giác cần suy luận nhưng tránh quá dài |
| **Stage B Blind Critic** | `V Pro` | `"low"` (đủ sâu để kiểm 5 hợp đồng mà giảm mạnh nguy cơ timeout 55s cuối bài) | `8.192` | Trong `b0006`, nhiều bài D2 đã qua `verify_artifact` nhưng hết giờ ngay ở Critic `medium` |
| **Bước thường** (gọi `python_exec` tiếp nối kế hoạch, `write_file`, `verify_artifact`, `biz_http` đọc lại, `doc_ocr`, bước `is_wrapup`) | `V Pro` (hoặc `V Swift`) | **`None` (TẮT suy luận)** | `8.192` | Phản hồi nhanh (`3–12s` thay vì `35–61s`), giảm tải token & timeout |
| **Fallback / Routine shift sang `V Swift`** | `V Swift` | `enable_thinking=False` trên bước thường; `True` chỉ khi lỗi/khó | `8.192` | Đáp ứng `p95 < 20s`, tránh cắt cụt `finish_reason=length` |

### Trụ cột 3 — Timeout Thích ứng theo Phân vị Trượt & Ngân sách Còn lại (`llm/gateway.py`)

Thay thế cặp số cứng `45s / 55s / 75s` bằng công thức **thích ứng theo tải thực tế của phiên chạy**:
1. Thu thập cửa sổ trượt các độ trễ thành công gần nhất theo từng tier (`samples`, tối đa 30 mẫu).
2. Khi chưa đủ mẫu (`< 5` mẫu), khởi tạo trần động an toàn theo ngữ cảnh (`base_cap`):
   - `reasoning=OFF`: khởi điểm từ giới hạn bảo vệ ngân sách lượt (tối thiểu `35s`, tối đa `60s`).
   - `reasoning=ON (low/medium)`: khởi điểm linh hoạt theo tải (tối thiểu `65s`, tối đa `95s`) — đủ bao phủ `max = 61,0s` của `V Pro` để **không cắt ngang yêu cầu đang hoàn tất ở giây 56**!
3. Khi đã có `>= 5` mẫu thực tế trên chính gateway hiện tại:
   - Tính `p95_live` trượt của tier đó.
   - Đặt `adaptive_cap = clamp(p95_live * 1.65 + 10.0, min_floor, max_ceiling)` với `max_ceiling` tự động giảm dần khi `task_remaining` còn thấp (luôn chừa tối thiểu `15s` cho fallback/ghi tệp).
   - **Quan trọng:** Với `V Pro` non-streaming khi `adaptive_cap >= 75s`, chỉ thử **1 lần chính + fallback ngay sang `V Swift`** nếu hết `adaptive_cap` (thay vì retry `V Pro` lần 2 tốn thêm `75s = 150s` trên 1 lượt!). Nhờ vậy:
     - Nếu `V Pro` chậm bình thường (`48s–65s`) → **thành công ngay ở lần 1**, 0 lãng phí!
     - Nếu `V Pro` thực sự treo/nghẽn → chuyển sang `V Swift` sau 1 lần thử thay vì đốt `110–150s`!

### Trụ cột 4 — Circuit Breaker Ngắn hạn cho `V Pro` khi Nghẽn Tải (`llm/router.py`)

- Theo dõi `consecutive_pro_timeouts` theo từng task (tăng khi `V Pro` timeout dẫn đến fallback, reset về `0` khi `V Pro` thành công):
  - Nếu `consecutive_pro_timeouts >= 2`: bật `_pro_circuit_open_until = monotonic() + 90.0` (hoặc `2` lượt thường kế tiếp).
  - Trong thời gian mạch mở: mọi **bước thường** đi thẳng sang `V Swift` ngay lập tức (0 giây lãng phí chờ `V Pro` treo!), trong khi **bước trọng yếu** (Critic, lỗi nặng) vẫn thử thăm dò lại `V Pro` sau khi hết thời gian mở mạch.
  - Ghi rõ sự kiện `pro_circuit_open` vào `harness_trace.jsonl` để kiểm toán minh bạch.

### Trụ cột 5 — Bảo vệ Critic Cuối bài & Không Mất Điểm Oan (`core/verifier.py`, `core/loop.py`)

- Trong `b0006`, các bài như `d2.bang-cong-luong.s0100` và `d2.max-theo-nhom.s0101` đã ghi xong tệp và qua `verify_artifact` (`issue_count = 0`) nhưng bị `timeout` ngay ở Stage B Critic vì Critic dùng `V Pro (medium)` bị nghẽn.
- Cải tiến:
  - Dùng `reasoning_effort="low"` cho Stage B Critic (giảm độ trễ trung bình từ `~40s` xuống `~12–18s`, vẫn giữ nguyên năng lực phát hiện lỗi 5 hợp đồng của `V Pro` 400B).
  - Cho phép Critic fallback an toàn sang `V Swift` (`max_tokens=4096`) nếu `V Pro` timeout ở bước Critic và thời gian còn `>= 25s`, thay vì để trống `UNCERTAIN` rồi hết giờ.

### Trụ cột 6 — Tối ưu Hợp lệ theo Giải đáp Chính thức BTC (`harbor_agent.py`, `tools/remote_tools.py`, `tools/cpu_ocr.py`)

1. **Chuyển nạp công cụ tĩnh vào `setup()` (360s riêng, không trừ vào 600s của `run()`):**
   - Upload trước `/tmp/vh_xlsx.py`, `/tmp/vh_offline_worker.py` và `/tmp/vh_period_ledger.py` trong `VNPTBuilderHarborAgent.setup(environment)`.
   - Tuân thủ tuyệt đối ranh giới BTC: `setup()` **chỉ chuẩn bị tệp công cụ tĩnh**, tuyệt đối không đọc `/app/files`, không xem đề bài và không gọi bất kỳ LLM nào.
2. **Tối ưu hợp lệ cho Desktop GUI (`DISPLAY=:99` & `gui.local:8000`):**
   - `x11_99`: tận dụng `xdotool` phóng to cửa sổ ứng dụng đang hoạt động (`windowsize`/`windowmove` hoặc `Alt+F10` / `xdotool getactivewindow`) và đọc tiêu đề cửa sổ ngay lượt chụp đầu để tránh bị cắt cột bảng; vẫn **100% chỉ đọc dữ liệu nghiệp vụ từ ảnh chụp màn hình** và giữ nguyên tường lửa `_GUI_SHELL_NET_RE`.
   - `http_8000`: gọi `GET http://gui.local:8000/v1/status` khi khởi tạo để xác nhận trạng thái dịch vụ GUI trước khi chụp ảnh đầu tiên.
3. **Định tuyến OCR theo Điểm Tin cậy (`confidence score`) giữa CPU → V Flash (`×1`) → V Pro (`×4`):**
   - Khẳng định dùng 100% trọng số gốc công bố trước `22/12/2026` (`Tesseract 5.5.4` + `vie.traineddata` và `RapidOCR 1.4.4 PP-OCR`), không fine-tune.
   - Bổ sung nhãn định tuyến tất định ngay trong đầu ra `doc_ocr` / `doc_table`:
     - `conf >= 85`: **`CPU_TRUSTED`** (dùng thẳng kết quả CPU OCR — **0 token LLM**).
     - `65 <= conf < 85`: **`VERIFY_FLASH`** (nếu cần đối chiếu lại, ưu tiên **`V Flash` trọng số `×1`** qua `batch_vision_read`).
     - `conf < 65` (hoặc trống / chữ viết tay / con dấu đỏ / chữ ký): **`ESCALATE_PRO`** (soi chi tiết bằng **`V Pro` trọng số `×4`** qua `doc_crop` / `view_image`).

---

## 3. Danh sách Tệp sẽ Chỉnh sửa trong `v0.15.0`

*(Chỉ thực hiện trong `c:\project\VNPT_AI\vnpt-builder-harness\` — **tuyệt đối không** đụng vào `track2-kit/kit/vnpt_harness` khi `b0006` đang chạy!)*

| Tệp | Thay đổi chính |
|---|---|
| `src/vnpt_harness/__init__.py` & `pyproject.toml` | Nâng phiên bản `0.14.4` → `0.15.0`. |
| `src/vnpt_harness/config.py` | Thêm `gateway_stream: bool = False`, `pro_routine_effort: str = "off"`, `critic_reasoning_effort: str = "low"`, biến env tương ứng. |
| `src/vnpt_harness/llm/telemetry.py` | Thêm bộ theo dõi phân vị trượt `record_latency(tier, sec)` + `p95(tier)`, bộ đếm `stream_timeouts` / `nonstream_timeouts` / `ttft_ms`. |
| `src/vnpt_harness/llm/gateway.py` | Mặc định `stream=self._default_stream` (`False`), thay trần cứng `45s/55s/75s` bằng `_compute_adaptive_timeout(tier, reasoning_effort, remaining)`, giảm `max_attempts` khi timeout dài để tránh đốt `2×75s`, bổ sung TTFT/chunk telemetry nếu bật stream. |
| `src/vnpt_harness/llm/router.py` | Bỏ `reasoning_effort` (`None`) cho bước thường `V Pro`; chỉ bật suy luận cho bước khó; thêm Circuit Breaker ngắn hạn `consecutive_pro_timeouts >= 2`; dùng `critic_reasoning_effort="low"` + fallback Critic sang `V Swift` khi `V Pro` timeout. |
| `src/vnpt_harness/core/loop.py` | Ghi bổ sung telemetry từng lượt (`reasoning_effort`, `mode`, `pro_circuit_open`) vào `harness_trace.jsonl`. |
| `src/vnpt_harness/harbor_agent.py` | Chuyển upload công cụ tĩnh (`vh_xlsx.py`, `vh_offline_worker.py`, `vh_period_ledger.py`) sang `setup()` (360s riêng, 0 đọc task/LLM); truyền `default_stream=config.gateway_stream` khi khởi tạo `OpenAIGatewayProvider`. |
| `src/vnpt_harness/tools/remote_tools.py` | Bổ sung kiểm tra `GET /v1/status` cho `http_8000` và hỗ trợ phóng to / đọc tiêu đề cửa sổ hợp lệ qua `xdotool` trên `x11_99` (chỉ đọc dữ liệu từ screenshot). |
| `src/vnpt_harness/tools/cpu_ocr.py` | Gắn nhãn định tuyến `confidence_tier` (`CPU_TRUSTED` / `VERIFY_FLASH` / `ESCALATE_PRO`) từ điểm tin cậy OCR để tối ưu trọng số token `1:2:4` ở Vòng 2. |
| `tests/test_v015_adaptive_gateway.py` | Bộ kiểm thử mới (10+ test): non-stream mặc định, tắt suy luận bước thường vs bật bước khó, tính `p95` trượt & timeout thích ứng, Pro Circuit Breaker sau 2 timeout liên tiếp, Critic `low` effort + fallback Swift. |

---

## 4. Quy trình Thực hiện & Kiểm chứng Theo Thứ tự Nghiêm ngặt

### Pha 1 — Hoàn tất & Đóng gói `b0006` (Đang chạy tự nhiên)
- [ ] Chờ `task-2029` (`b0006`, `v0.14.4`) chạy xong đủ `100/100` task (~1,5–2 giờ nữa từ `09:30`).
- [ ] Chạy `scripts/analyze_batch.py jobs/b0006` kiểm toán toàn diện (`100/100` trial, `0` exception, `0` missing trajectory, ZIP `< 200 MB`, phân tích điểm yếu theo miền).
- [ ] Chạy `track2 submit pack b0006` → nộp `batch_b0006.zip` lên Portal lấy mốc điểm chính thức (1/5 lượt ngày `26/12`).

### Pha 2 — Triển khai & Kiểm thử Cục bộ `v0.15.0`
- [x] Cài đặt đầy đủ 6 trụ cột vào `vnpt-builder-harness/src/vnpt_harness/` (triển khai song song qua 2 subagent: Worker 1 `Gateway/Router` + Worker 2 `Setup/GUI/OCR`).
- [x] Chạy toàn bộ `pytest` (**`218/218` passed** trong `30,52s`) và `ruff check src tests scripts` = **0 lỗi**.
- [ ] Sau khi `b0006` đã đóng gói xong, đồng bộ `v0.15.0` sang `track2-kit/kit/vnpt_harness`.

### Pha 3 — Kiểm chứng Thực tế (Smoke A/B) trước khi Chạy `b0007`
- [ ] Chạy kiểm chứng nhanh trên **4 task đại diện từng timeout ở `b0006`**:
  1. `d2.max-theo-nhom.s0101` (từng đốt `330s` retry trên 3 lượt)
  2. `d2.bang-cong-luong.s0100` (từng hết giờ ở Critic)
  3. `d1.cap-nhat-gia-hang-loat.s0101` (web batch + readback)
  4. `d5.don-hang-b2b.s0101` hoặc 1 task D5 timeout của `b0006`
- [ ] **Tiêu chí đạt để phát hành `b0007`:**
  - `4/4` task kết thúc `completed / verified_pass` (0 timeout, 0 lỗi 429).
  - Độ trễ trung bình bước thường giảm rõ rệt (`< 15s`), tổng thời gian lãng phí retry ~ `0s`.
  - Chạy lại tối thiểu 2 bài mẫu có bộ chấm BTC (`d3.chuyen-du-lieu-cu.s0004`, `d5.xep-lich-phong-van.s0001`) xác nhận vẫn đạt `1.0 / 1.0` (không giảm độ chính xác khi tắt suy luận bước thường!).

### Pha 4 — Chạy Chính thức `b0007` & Chuẩn bị Vòng 2 Private
- [ ] Chạy `track2 batch run --batch-id b0007 --agent-import-path vnpt_harness.harbor_agent:VNPTBuilderHarborAgent -n 1`.
- [ ] Kiểm toán, đóng gói `track2 submit pack b0007`, nộp Portal và so sánh điểm `b0006` vs `b0007`.
- [ ] Nâng cấp `Dockerfile` đúng chuẩn Vòng 2 Private (`harbor==0.27.0`, `tesserocr` + `rapidocr-onnxruntime` + `vie.traineddata` offline, bỏ Playwright/Chromium, kiểm thử `--network none --read-only --user 65534:65534`, `image.tar.gz ≤ 2 GB`).

---

## 5. Rủi ro & Biện pháp Phòng ngừa

| Rủi ro | Cách phòng ngừa trong `v0.15.0` |
|---|---|
| Tắt `reasoning_effort` ở bước thường làm giảm chất lượng suy luận trên bài toán phức tạp (tính bảng lương, đối chiếu B2B, luật loại trừ) | Giữ `reasoning_effort="medium"` ở **Turn 1**, mọi lượt phục hồi lỗi/stall, và cho phép bật lại qua 1 biến môi trường `VNPT_PRO_ROUTINE_EFFORT=low` nếu kiểm chứng A/B trên BTC Examples cho thấy bất kỳ sụt giảm điểm nào. |
| Timeout thích ứng tăng quá cao khi gateway đang treo thật | Kẹp trần tuyệt đối (`max_ceiling ≤ 95s`) và chỉ thử **1 lần Pro + fallback ngay sang Swift**, đảm bảo 1 lượt không bao giờ đốt quá 1 lần trần dù gặp nghẽn nặng. |
| Ảnh hưởng tới `b0006` đang chạy | Giữ tách biệt 100%: không ghi bất kỳ tệp nào vào `track2-kit/kit/` trong suốt thời gian `task-2029` còn `RUNNING`. |

---

## 6. Checklist Kiểm toán & Hiệu chuẩn các Mục Fix cứng ngoài Tài liệu BTC (Đề mục Rà soát)

Mục tiêu: không để bất kỳ con số dự cảm hay từ khóa cứng nào âm thầm gây lãng phí token/thời gian hoặc làm giảm độ tổng quát trên đề Vòng 2 Private.

### 6.1. Đã xử lý / Đang xử lý ngay trong `v0.15.0`
- [x] **Mục 1 — Timeout cứng `stream=45s` / `non-stream=55s/75s` & retry 2 lần trên V Pro (`llm/gateway.py`):** Thay bằng `stream=False` mặc định + Adaptive Timeout theo `p95` trượt (`65–95s` suy luận ON, `35–65s` suy luận OFF) + chỉ thử 1 lần V Pro trước khi fallback V Swift.
- [x] **Mục 2 — Ép bật `reasoning_effort="low"` mọi lượt thường & `"medium"` cho Critic (`harbor_agent.py`, `llm/router.py`):** Chuyển bước thường về `None` (tắt suy luận theo Mục 3.3 API v1.2), hạ Critic xuống `"low"` + cho phép fallback V Swift.
- [x] **Mục 3 — `quota_wait` trừ thẳng vào `request_budget=50s` (`llm/gateway.py`, `llm/router.py`):** Đã tách `quota_deadline_monotonic` khỏi ngân sách HTTP từng lượt từ `v0.14.4` (còn cần rà tiếp mốc `reserve=120–150s` của `ProgressGuard` ở mục 6.2).
- [x] **Mục 5 — Ghép 4 trang PDF (`pdf_sheets=True`) làm mờ dấu (`harbor_agent.py`):** Đã thu hẹp chỉ áp dụng riêng cho B2B từ `v0.14.1`.

### 6.2. Tiến độ Xử lý 7 Đề mục Hiệu chuẩn & Tổng quát hóa (`v0.15.1` — `274/274` test passed, `ruff` 0 lỗi)
- [ ] **Mục 4 — Ngưỡng dịch chuyển Pro → Swift (`pro_wait > 20s`, `swift_wait <= 4s`, tiết kiệm `> 12s` trong `llm/router.py`):** Chờ đo tỷ lệ kích hoạt và tác động điểm số thực tế trên **`b0007`**.
- [x] **Mục 6 — Giãn cách tĩnh `spacing=2.8s/1.8s` (`llm/quota.py`):** Đã chuyển sang **Adaptive RPM Spacing** (`0s` khi `< 50%` cửa sổ 60s và 0 lỗi 429; `0.5×` khi `50–80%`; `1.0×` khi `>= 80%` hoặc sau 429).
- [x] **Mục 7 — Ước lượng token cứng `chars/3.0` (`core/context.py`, `core/loop.py`):** Đã thêm `ContextAndImagePruner.calibrate()` hiệu chỉnh EMA `[0.65, 1.85]` theo `resp.usage.input_tokens` thật sau mỗi lượt.
- [x] **Mục 8 + #3 — Mốc `ProgressGuard` (`core/progress_guard.py`):** Đã nới trần `request_budget` lên `95s / 75s` đồng bộ với `AdaptiveTimeout` và bỏ cắt oan khi còn `> 60s`.
- [x] **Mục 9 — `StuckLoopDetector` nổ 0 lần (`core/guards.py`):** Đã mở rộng phát hiện dao động lặp ngữ nghĩa cho `desktop_gui` và `biz_http` (`>= 4` lần cùng hành động/URL không có mutation xen giữa).
- [x] **Mục 10 — Nhánh từ khóa & Regex Stage A cho Vòng 2 Private (`core/verifier.py`, `harbor_agent.py`):** Đã tổng quát hóa đọc quy chế trên mọi `/app/<dir>/` và `doc_ocr`/`python_exec`, nâng cấp phân tích AST theo thứ tự nguồn cho `python_exec`/`bash` POST+GET read-back, tổng quát hóa `instruction_forbids_input_edits`, và bọc fail-open toàn bộ `GuiLedger`, `period_scan`, `B2BOrders`.
- [x] **Mục 11 — Ngưỡng điểm tin cậy OCR (`scripts/calibrate_ocr_confidence.py`, `tools/cpu_ocr.py`, `tools/offline_documents.py`):** Đã đo thực nghiệm trên **`54` mẫu thật** (0 token LLM) và chốt ngưỡng riêng theo thang điểm từng engine (**Tesseract 5 LSTM: `80 / 90`**, **RapidOCR PP-OCR: `88 / 93`** — `0/8` lọt hóa đơn viết tay, tin cậy `66,7%–74,1%` trang với 0 token, cấu hình được qua env).

