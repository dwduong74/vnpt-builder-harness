# VNPT Builder Harness (`v0.16.2`)

AI Agent Harness cho **VNPT AI Hackathon 2026 – Sovereign Intelligence, Now! (Track 2: The Builder)** — đội **Sunflower**.

- **Entrypoint Harbor (`BaseAgent`):** `vnpt_harness.harbor_agent:VNPTBuilderHarborAgent`
- **Phiên bản đóng băng nộp Vòng 2 Private:** `v0.16.2` (`source_hash = 961eca1d36b8a9c7`, `63/63` tệp khớp 1-1 với Docker image)
- **Kiểm thử tự động:** `437/437` pytest passed · `ruff` 0 lỗi
- **Báo cáo kỹ thuật (4 trang):** [docs/bao_cao_ky_thuat_v0.16.2.pdf](docs/bao_cao_ky_thuat_v0.16.2.pdf)

---

## Kiến trúc tổng quan

```text
setup() (≤360s, tĩnh) ──► Turn-0 Probe (file, web/JS keys, GUI) ──► BuilderAgentLoop (≤70 lượt, 585s)
                                                                            │
                                             ┌──────────────────────────────┴──────────────────────────────┐
                                             ▼                                                             ▼
                                  ThreeTierRouter & MinuteBudget                           ActionPolicyLedger & TwoStageVerifier
                       • V Flash (128K): đọc tài liệu dài, batch Vision, nén          • Khóa nguyên tử theo đối tượng/chuỗi thư
                       • V Swift (64K): orchestrator mặc định (Private)               • Nhả khóa trên xác nhận 2 bước & HTTP 4xx
                       • V Pro   (64K): Turn 1, http_8000 GUI, Critic, tràn đối xứng  • Stage A (0 tok) + Stage B Blind Critic
```

### Các thành phần chính trong `src/vnpt_harness/`
- **`harbor_agent.py`:** Lớp `VNPTBuilderHarborAgent(BaseAgent)`, tách bạch pha `setup()` nạp 5 helper tĩnh vào `/tmp/` (`vh_xlsx.py`, `vh_offline_docs.py`, `vh_period_ledger.py`, `vh_batch_http.py`, `vh_verifier_probe.py`) và pha `run()` với Turn-0 probe (trích form/route ưu tiên verb ghi kèm khóa JSON từ JS SPA như `KEYS:POST ... (keys: to, subject, body, inReplyTo)`).
- **`llm/`:** `OpenAIGatewayProvider` (non-stream mặc định, adaptive timeout theo `p95` trượt, tách `LocalQuotaDeadlineError` khỏi timeout mạng), `MinuteBudget` (Public `20 RPM / 190K TPM` & Private `30 RPM / 290K TPM` + `Semaphore(5)`), và `ThreeTierRouter` (giữ `http_8000` GUI trên V Pro, dịch chuyển đối xứng `Swift ↔ Pro` khi bucket kia rảnh).
- **`core/`:** `BuilderAgentLoop`, `TimeBudgetGuard`, `ContextAndImagePruner` (giữ tối đa 2 ảnh toàn cảnh, hiệu chỉnh EMA token thô, nén tại `35,2K`), `StuckLoopDetector`, `ActionPolicyLedger`, và `TwoStageVerifier` (Stage A xác định + Stage B Critic `json_schema`).
- **`tools/`:** Công cụ tương tác 100% qua `environment.exec` — `bash`, `python_exec`, `read_file`, `write_file`, `verify_artifact`, `biz_http` (giữ tiêu đề bảng HTML, ghi sổ đối chiếu giá), `b2b_orders` (đối chiếu B2B trên CPU + xác nhận readback vào `ActionPolicyLedger`), `desktop_gui` (thống nhất `gui.local:8000` & X11 `DISPLAY=:99`), và OCR ngoại tuyến (`cpu_ocr.py`: Tesseract 5 LSTM `vie.traineddata` + RapidOCR PP-OCR nguyên bản công bố trước `22/12/2026`).

---

## Cài đặt & Chạy kiểm thử cục bộ

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate  |  Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"

# Chạy toàn bộ bộ kiểm thử & linter
pytest -B -q -p no:cacheprovider
ruff check src tests
```

## Đóng gói Docker cho Vòng 2 Private (`linux/amd64`)

```bash
docker build --platform linux/amd64 -t vnpt-builder-harness:v0.16.2 .

# Tự kiểm tra theo ràng buộc Mục 7 BTC (không mạng, chỉ đọc, non-root uid 65534)
docker run --rm --network none --read-only --user 65534:65534 \
  --tmpfs /tmp:size=1g --tmpfs /work:size=1g -e HOME=/work \
  --cap-drop ALL --security-opt no-new-privileges --memory 4g --cpus 2 \
  -e LITELLM_LOCAL_MODEL_COST_MAP=True --entrypoint python vnpt-builder-harness:v0.16.2 -c "
import importlib, importlib.metadata, platform
from harbor.agents.base import BaseAgent
cls = getattr(importlib.import_module('vnpt_harness.harbor_agent'), 'VNPTBuilderHarborAgent')
assert issubclass(cls, BaseAgent)
print('OK', platform.python_version(), 'harbor', importlib.metadata.version('harbor'))
"
```

---

## Kết quả nổi bật
- **Vòng 1 Public Test (Portal BTC):** Đỉnh **`89,5`** điểm (`b0003`, `100/100` bài, `0` exception).
- **Bản nền `v0.16.1` (`694b2b2b92157006`):** `429/429` test, **`6/6` bài mẫu chính thức BTC = `1.000`** (`18,7` phút, `0` timeout, `cb=0`), `16/24` ca khó đạt.
- **Bản đóng băng Vòng 2 `v0.16.2` (`961eca1d36b8a9c7`):** `437/437` test, `ruff` 0 lỗi, khắc phục trực tiếp dưới định tuyến Private trên các ca khó (`K02`, `K06`, `K09`, `K10`, `K12`) và vượt toàn bộ kiểm thử offline Mục 7 BTC (`amd64 /harness`, `Python 3.12.16`, `harbor 0.27.0`, Dual-OCR ngoại tuyến).

## Cấu trúc thư mục

```text
vnpt-builder-harness/
├── src/vnpt_harness/     # Gói mã nguồn chính (63 tệp, khớp 1-1 với image nộp)
├── tests/                # Bộ kiểm thử tự động (437 unit tests)
├── docs/                 # Tài liệu kiến trúc, kế hoạch & bao_cao_ky_thuat_v0.16.2.pdf
├── reports/              # Biên bản kiểm chứng chốt (v0.16.1, v0.16.2, audit API/A-B)
├── scripts/              # Công cụ phân tích batch, hiệu chuẩn OCR & audit
├── Dockerfile            # Dựng image linux/amd64 offline (không VOLUME, non-root)
├── pyproject.toml        # Khai báo gói & phụ thuộc
└── .env.example          # Mẫu biến môi trường (không chứa khóa API)
```
