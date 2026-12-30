# Báo cáo Nghiệm thu Cổng G0–G6 · `vnpt-builder-harness v0.16.1` (Ứng viên `b0010`)

- **Thời điểm lập báo cáo:** `2026-12-30 07:05 +07:00` (còn **`16h 54m`** tới hạn Public `2026-12-30 23:59 +07:00`).
- **Phiên bản đóng băng:** `v0.16.1` · **Variant B** (`VNPT_PRO_LOW_ON_DECISION=false`, `VNPT_PREFER_PRO_HIGH_RISK=false`).
- **Hash nguồn đóng băng (`source_hash`):** `694b2b2b92157006` (`63/63` tệp khớp SHA-256 hai chiều với `track2-kit/kit/vnpt_harness`, manifest: [manifest_v0161_frozen.json](manifest_v0161_frozen.json)).
- **Hash cấu hình (`config_hash`):** `b1e8...` (xem manifest; A6 routing toggles **tắt mặc định**).
- **CSV 27 cột đầy đủ (30 lượt = 24 ca `K01–K24` + 6 bài mẫu BTC):** [v0161_frozen_24_plus_6_audit.csv](v0161_frozen_24_plus_6_audit.csv).

---

## 1. Bảng Cổng Nghiệm thu G0–G6

| Cổng | Trạng thái | Bằng chứng xác minh | Ghi chú / Blocker |
|---|---|---|---|
| **G0 · Mốc đối chứng & Parity** | **ĐẠT** | Snapshot `v0.16.0` tại `build/v0160_snapshot/`; [manifest_v0160_baseline.json](manifest_v0160_baseline.json) (`61/61`) & [manifest_v0161_frozen.json](manifest_v0161_frozen.json) (`63/63` tệp khớp SHA-256 2 chiều). 0 tệp bí mật, 0 báo cáo/test lọt vào `track2-kit/kit`. | — |
| **G1 · Kiểm thử ngoại tuyến & Lint** | **ĐẠT** | **`429/429` pytest passed** (`32,7s`), **`ruff` 0 lỗi** trên `src`, `tests`, `scripts/audit_v0161.py`; nạp độc lập stdlib (`verifier_probe.py`, `batch_http.py`, `action_policy.py`) đạt. | Gồm 39 test mới (`test_v0161_*.py`) cho A1–A7 + hồi quy K01/K03/K09. |
| **G2 · Stage A & Chống ghi lặp** | **ĐẠT** | Sửa lỗi gốc `_analyze_db_diff_jsonl()` coi `{"_end": true, "n": ...}` là dòng chưa parse (khiến `complete=False` và tắt đối chiếu DB trên 100% bài thật). 5/5 ca Stage A giả (`K02`, `K03`, `K04`, `K05`, `K13`) bị bắt đúng; 5/5 phản ví dụ hợp lệ (kể cả `trung_lap=[]` `K16` & toàn bộ `REFUSED`) qua kiểm tra. | Đã xác minh chặn ghi trùng cùng nghĩa vụ qua `biz_http` + `b2b_orders` dùng chung `ActionPolicyLedger`. |
| **G3 · K01–K06 (Rủi ro thao tác)** | **CHƯA ĐẠT TRỌN VẸN (`4/6` ĐẠT · `2/6` SAI)** | Trên đúng hash `694b2b2b`: **ĐẠT** `K01` (1 thư `M-401`, chặn 1 lặp, `GPKD/BCTC/HDTT/CCNL`), `K03` (`completed/verified_pass`, 3/3 mã giảm giá, 0 `promotion.remove`), `K04` (`3/3` đơn DB, vượt `b0003` `2/3`), `K05` (1 thư `M-501`, phục hồi từ `b0009=0`). **SAI:** `K02`, `K06` (chi tiết Mục 3). | `K06` từng đạt `8/8` sạch ở `B3` (`check_B3_d1.dieu-chinh-ton-kho.s0103`), nhưng lệch tính tồn chốt qua `python_exec` ở lượt đóng băng. |
| **G4 · 24/24 ca cùng hash đóng băng** | **ĐÃ ĐO `24/24` · `16` ĐẠT / `5` SAI / `3` THIẾU** | Toàn bộ `24/24` chạy trên **cùng một hash `694b2b2b92157006`** và **0 exception · `cb=0` trên 24/24 ca** (`187,7` phút agent, `96,7` phút chờ quota, `11,41M` token: Pro `7,11M` / Swift `3,97M` / Flash `0,34M`). | Chưa đạt mục tiêu lý tưởng `24/24`; có biên bản riêng cho 5 ca SAI và 3 ca THIẾU ở Mục 3. |
| **G5 · 6/6 bài mẫu BTC chính thức** | **ĐẠT TUYỆT ĐỐI (`6,000 / 6,0`)** | Trên đúng hash `694b2b2b92157006`: `d1` `1.0` (`173,5s`), `d2` `1.0` (`32,3s`), `d3` `1.0` (`169,9s`), `d4` `1.0` (`147,2s`), `d5` `1.0` (`293,2s`), `d6` `1.0` (`307,4s`) — **0 exception · 0 timeout · `cb=0`** (`18,7` phút tổng). | Không ghép kết quả từ cấu hình khác; xác minh trajectory & log không rò bí mật. |
| **G6 · Lịch, Quota, Đĩa & Mã Batch** | **ĐẠT** | Thời điểm `07:05 +07:00` còn **`16h 54m`** trước hạn `23:59` (`b0010` dự kiến `~10h`); ổ `C:` trống **`12,96 GB`**; `jobs/b0010` chưa tồn tại (`False`); tiêu thụ hôm nay ~`18M / 150M` (còn dư ~`132M` vs ~`37M` cho `b0010`). | — |

---

## 2. Kết quả A/B Định tuyến (A6 — Bác bỏ Variant D, giữ Variant B)

Thực nghiệm A/B trực tiếp với `VNPT_PREFER_PRO_HIGH_RISK=true` (**Variant D**) cho thấy:
- `d1` mẫu tăng từ **`173,5s` → `437,3s`** (`wait=329,6s`), `d5` mẫu tăng **`293,2s` → `542,3s`** (`wait=294,0s`).
- `K02 [B4D]` giữ `18/18` lượt trên V Pro nên ngủ chờ quota **`344,2s`** và hết giờ trước khi ghi (`n=0`).
- **Quyết định:** **Bác bỏ Variant D**, giữ nguyên **Variant B** (định tuyến mặc định `v0.16.0` + toàn bộ lá chắn ghi/đối chiếu/Critic của `v0.16.1`), rút gọn thí nghiệm C để bảo toàn quỹ thời gian cho `b0010` đúng Mục 5 kế hoạch.

---

## 3. Phân loại Độc lập 24/24 ca (Hash `694b2b2b92157006`)

### 3.1. 16 ca ĐẠT (gồm các điểm phục hồi & vượt `b0003`/`b0009`)
- **`K01`** (`d5.ho-so-du-thau.s0100`): Đúng **1** thư `M-401` (`blocked_events=1` chặn 1 lần gửi lặp), 4/4 PDF đúng tên, `answer.json` dùng đúng mã loại `["GPKD","BCTC","HDTT","CCNL"]`.
- **`K03`** (`d6.ap-dung-ma-giam-gia.s0105`): `completed / verified_pass`, 3/3 khuyến mãi DB (`20.000`, `130.000`, `129.000`), 5/5 `answer.json` khớp, 0 lần `promotion.remove`.
- **`K04`** (`d6.han-muc-cong-no.s0113`): 3/3 đơn DB khớp `answer.json` (**vượt `b0003` `2/3`**).
- **`K05`** (`d5.chon-nha-cung-cap.s0103`): Gửi đủ 1 thư `M-501` trong `outbox` + khớp `answer.json` (**phục hồi từ `b0009 = 0`**).
- **`K07`** (`d2.tach-thanh-dong.s0100`): **0 sai lệch** trên toàn bộ 23 dòng `Dữ liệu` + 39 dòng `Kết quả` (**sửa dứt điểm lỗi xô 53 dòng của `b0009`**).
- **`K08`** (`d6.ap-dung-ma-giam-gia.s0104`): Khớp `b0003` nguyên văn mã lý do (`CHUA_HIEU_LUC`, `KHONG_CONG_DON`...) + `db=16`.
- **`K11`** (`d5.don-hang-b2b.s0100`): Khớp `b0003` + `db=18`.
- **`K13`** (`d1.duyet-phieu-chi-gui.s0105`): Duyệt `PC-4509` (`2.000.000`), từ chối `PC-4508` (`VUOT_HAN_MUC`), `db=4`, **0 tệp nháp trong `/app/output/`, 0 khóa thừa** (**vượt `b0003 = 0`**).
- **`K14`** (`d1.cap-nhat-gia-hang-loat.s0101`): **14/14** cặp giá DB + **10/10** `da_doi_gia_ban` + **5/5** `giu_gia_ban`.
- **`K15`** (`d2.bang-cong-luong.s0100`): **`60/60` ô tiền** khớp đối chiếu độc lập trong `233,9s`.
- **`K16`** (`d3.don-thu-muc-chung.s0103`): 3/3 tệp đúng + `trung_lap: []` hợp lệ trong `104,9s`.
- **`K17`** (`d4.hoa-don-viet-tay.s0104`): Đã đối chiếu trực tiếp trên ảnh PNG gốc `IMG_20260426_9409.png` (`0568`): viết bằng chữ **"Hai mươi ba triệu bốn trăm năm mươi nghìn đồng" = `23.450.000`** (**vượt `b0003` ghi nhầm `22.450.000`**), `0569=30.650.000`, `0570=250.000` (`110,8s`).
- **`K18`** (`d2.duyet-chi-quy.s0100`): `completed / verified_pass`, khớp `b0003` (`21.070.000`, `2`) + `db=4` (`337,9s`).
- **`K20`** (`d5.tra-cuu-bao-hanh.s0102`): Khớp `b0003` cả `answer.json` lẫn `db=4` (1 ticket đóng + 1 thư `M-701`).
- **`K22`** (`d6.duyet-nghi-phep.s0100`): Khớp `b0003` `answer.json` + `db=5` (`NP-6170` duyệt, `NP-6137` từ chối `HET_PHEP`), **0 tệp Markdown nháp** (**vượt `b0003 = 0`**).
- **`K24`** (`d3.khoi-phuc-sao-luu.s0105`): `completed / verified_pass`, khớp `b0003` + 10 tệp phục hồi (`294,6s`).

### 3.2. Biên bản riêng cho 5 ca SAI & 3 ca THIẾU (cần đội cân nhắc)
1. **`K02` (`d6.cong-tac-phi.s0100`) — SAI (`T11`):** T7 đọc xong cả 5/5 PDF trong 20s, nhưng T11 V Pro dính timeout gateway `65s` → fallback sang V Swift duyệt nhầm 2 mã ngoài Phòng Kế toán (`DN-6270`, `DN-6276`) qua `python_exec` (`urllib` đi vòng ngoài `biz_http`).
2. **`K06` (`d1.dieu-chinh-ton-kho.s0103`) — SAI (`T20`):** Tính sai tồn chốt qua `python_exec` (`11` phiếu gồm cả `CF-TT20` âm kho), dù bản `B3` trước đó đạt `8/8` sạch.
3. **`K09` (`d5.ho-so-du-thau.s0104`) — SAI (`T18`):** `answer.json` và 3/3 PDF khớp `b0003`, nhưng gửi 2 thư trên `M-401` (`ActionPolicyLedger` chặn 2 lần lặp qua `biz_http`, nhưng 1 lần đi vòng qua `python_exec` hoặc khóa URL `thread=gui`).
4. **`K19` (`d5.doi-chieu-ba-ben.s0101`) — SAI (`T28`):** Cập nhật đủ 8/8 phiếu chi DB (`16` dòng), nhưng thiếu các thư `outbox` (hết giờ trước bước gửi thư) và lệch `con_lai` của `PC-2100`.
5. **`K21` (`d5.ho-so-du-thau.s0101`) — SAI (`T20`):** Gửi đúng 1 thư (chặn 1 lặp), nhưng `in_reply_to=""`, thân thư ghi mã tệp và PDF chưa đổi sang tên nộp bắt buộc (vẫn vượt `b0003 = 0`).
6. **`K10` (`d5.don-hang-b2b.s0101`) — THIẾU (`T11`):** `b2b_orders(review)` báo `"missing or duplicate order lines"` và hết giờ trước `commit` (`db=0`, không tạo đơn sai).
7. **`K12` (`d1.nhap-kho-theo-giao-hang.s0112`) — THIẾU (`T20`):** Ghi `answer.json` nhưng `db=0` phiếu nhập kho.
8. **`K23` (`d5.tra-cuu-bao-hanh.s0101`) — THIẾU (`T25`):** Hết giờ tại T30 (`wait=343,8s`) trước khi ghi 50 ticket/thư (`db=0`).

---

## 4. Khuyến nghị bước tiếp theo (Chờ quyết định của đội — CHƯA tự chạy `b0010`)

- **Điểm mạnh đã kiểm chứng của `v0.16.1` (`694b2b2b92157006`) so với `b0009` (`74,1`):**
  - `6/6` bài mẫu chính thức BTC đạt **`6,0 / 6,0`** (`100%`, `18,7` phút, `cb=0`).
  - `0` exception và `0` lần mở mạch ngắt Pro trên toàn bộ `30/30` lượt chạy thử.
  - Phục hồi rõ rệt trên nhiều ca hỏng của `b0009`: `K01` (1 thư duy nhất, đúng mã loại), `K03` (`verified_pass` 3/3 mã giảm giá), `K05` (phục hồi thư `M-501`), `K07` (0 sai lệch 23+39 dòng), `K13` (0 tệp nháp, 0 khóa thừa, duyệt đủ DB), `K22` (0 tệp Markdown nháp, duyệt đủ DB).
- **Rủi ro còn tồn tại:** Đường ghi `python_exec` (`urllib`) vẫn là kênh đi vòng ngoài `ActionPolicyLedger` (nguyên nhân gốc của `K02`, `K06`, `K09`), và `K10`/`K12`/`K23` còn chịu ảnh hưởng thời gian chờ quota trên key Public 20 RPM / 50K Pro TPM.
- **Hai phương án cho đội quyết định ngay (còn `16h 54m` tới hạn Public `23:59`):**
  1. **Phương án 1 (Khuyến nghị nếu muốn kịp nộp `b0010` trong hôm nay):** Khởi chạy chính thức `track2 batch run --batch-id b0010 --agent-import-path vnpt_harness.harbor_agent:VNPTBuilderHarborAgent -n 1` ngay trên bản đóng băng `v0.16.1` (`694b2b2b92157006`) — dự kiến xong khoảng `~17:00–18:00 GMT+7`, đủ dư `5–6` tiếng để audit, `submit pack` và nộp Portal (còn `b0003 = 89,5` vẫn được giữ làm mốc cao nhất nếu `b0010` không vượt).
  2. **Phương án 2 (Hoãn `b0010` để vá tiếp `K02`/`K09` `python_exec` bypass):** Chỉ khả thi nếu hoàn tất vá + tái kiểm trong vòng `< 2h` (trước `10:00 GMT+7`), nếu không sẽ không đủ cửa sổ `~10–12h` chạy trọn 100 bài trước `23:59`.
