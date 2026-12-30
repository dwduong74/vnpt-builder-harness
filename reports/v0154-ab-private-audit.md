# Kiểm chứng v0.15.4 · context, quota và image Private

## Mốc đối chiếu đã xác minh

| Task `verify_v0154` | Thời gian | Trạng thái Harness | Kiểm tra độc lập |
|---|---:|---|---|
| D1 cập nhật giá `s0101` | 565,27 s | `timeout`, `missing_evidence` | 14/14 cặp giá nhập và giá bán bằng `b0003`, không có sản phẩm cập nhật ngoài danh sách đối chiếu, `answer.json` bằng nhau theo JSON |
| D2 bảng lương `s0100` | 105,74 s | `completed`, `verified_pass` | Tính lại theo quy chế và dữ liệu public cho kết quả 12/12 nhân viên, 60/60 ô tiền và đúng tiêu đề |

Ở D1, Turn-0 ghi nhận 35 route. Input T3 giảm từ 19.340 ở v0.15.3 xuống 10.886 token. Thời gian chờ limiter của toàn lượt v0.15.4 là **381,546 s**, thời gian gateway **156,158 s**, không ghi timeout HTTP hoặc 429. `latency_ms` mỗi lượt gồm nhiều khoản. Ví dụ T24 là 60,844 s nhưng riêng HTTP cuối là 19,828 s, T26 tương ứng 47,094 s và 12,188 s. T9, T13 và T15 của lượt cũ có độ trễ ngoài HTTP cuối lần lượt khoảng 46,8 s, 42,4 s và 51,5 s. Trace cũ không có cặp `pro_wait`/`swift_wait` và các cờ định tuyến tại ba lượt này. [Số liệu kiểm tra](v0154-ab-evidence.json)

Trace v0.15.3 xác nhận T2 đưa 12.063 ký tự từ PNG vào output của `inspect_document`, T19 thấy trang chưa đăng nhập và T24 có `HTTP Error 501: Unsupported method` dù tool đánh dấu `is_error=false`. Ba sự kiện này xác nhận lỗi từng xảy ra. Chênh lệch giữa hai phiên bản còn gộp nhiều bản vá, nên không thể tách phần quota tiết kiệm được do riêng bản vá PNG. [Trace D1 v0.15.3](../build/btc-api-audit/public_price_nonstream/d1.cap-nhat-gia-hang-loat.s0101__5eBHwTL/agent/harness_trace.jsonl)

## Replay quota Private

Giữ nguyên thứ tự model, `input_tokens + output_tokens` và thời lượng attempt thành công cuối của 27 lượt Orchestrator trong D1. Replay dùng đồng hồ ảo, tối đa một request đồng thời và giữ `30 RPM / 290K TPM` của biên an toàn trong mã. Biến duy nhất là trần token theo model. Replay không gồm các request Critic, request lỗi, thao tác công cụ và tác động lên chất lượng mô hình.

| Chính sách limiter | Chờ quota | Tổng thời gian replay |
|---|---:|---:|
| Hiện tại, có trần từng model | 141,416 s | 286,418 s |
| Dùng chung quota, bỏ trần từng model | 0 s | 145,002 s |

Kết quả đo ảnh hưởng của limiter đối với cùng một chuỗi yêu cầu. Hướng dẫn §6.3 của BTC áp dụng **30 RPM, 300K TPM và tối đa 5 request đồng thời** cho mỗi task Private. Các lượt live chẩn đoán vẫn dùng chế độ Public, dưới key đội. [Replay và mã nguồn](v0154-ab-evidence.json) · [Hướng dẫn Vòng 2](../../BTC_DOC/v2/Tài_liệu_mô_tả_phương_thức_nộp_bài_Track_2_The_Builder_Vòng_2.pdf)

## Phương pháp A/B context Public

Hai lượt chạy cùng task D1, cùng mã Harness v0.15.4, `track2 -n 1`, non-stream và profile Public. Cả hai dùng cùng bộ ghi số đo định tuyến. Biến thử đặt ngưỡng 1.200 ký tự cho kết quả `bash`, `python_exec` và `biz_http` cũ, giữ đầu và đuôi, giữ nguyên các lượt assistant/tool gần nhất, thông điệp được ghim và các output đọc/tính chuyên dụng. Logic thử ở ngoài mã được đóng gói. Tiêu chí so sánh gồm số token, thời gian quota, thời điểm lưu tệp và độ khớp của giá đã lưu cùng `answer.json`. [Adapter thí nghiệm](audit-tools/audit_v0154_ab.py)

Kiểm tra lịch sử tổng hợp cho thấy nhánh cắt giữ cặp `tool_call_id`, kết quả đọc quy chế và ba lượt cuối. Với lịch sử này, ước lượng context giảm từ 8.647 xuống 6.223 token và cắt 7.269 ký tự. Mức giảm này thuộc fixture, độc lập với kết quả lượt live.

| Chỉ số D1 chạy thật | Đối chứng | Cắt sớm output cũ |
|---|---:|---:|
| Thời gian tổng | 538,11 s | 572,86 s |
| Thời gian chờ quota | 394,889 s | 384,409 s |
| Thời gian gateway | 109,171 s | 130,232 s |
| Request API | 38 | 35 |
| Timeout HTTP / HTTP 429 | 0 / 0 | 0 / 0 |
| Tổng token vào của Orchestrator | 698.089 | 691.611 |
| Token vào trung vị mỗi lượt | 15.627 | 19.930 |
| Ký tự cắt sớm | 0 | 10.775 qua 6 lượt |
| Bản ghi giá được cập nhật / khớp hoàn toàn mốc `b0003` | 14 / 14 | 1 / 0 |
| `answer.json` khớp mốc `b0003` | Có | Không |
| Trạng thái Harness | `timeout`, `missing_evidence` | `timeout`, `missing_evidence` |

Nhánh cắt sớm giảm **10,480 s** chờ quota và **6.478 token vào** của Orchestrator, nhưng mất thêm **34,75 s** và không đạt đối chiếu giá. Các chuỗi hành động đã tách nhau trước can thiệp. Ngay T4, đối chứng dùng 10.931 token vào còn nhánh thử dùng 12.601, trong khi lần cắt đầu tiên xảy ra ở T16. Một cặp chạy đủ để từ chối đưa cấu hình thử vào bản nộp theo điều kiện nghiệm thu của bài này, nhưng chưa đủ để quy chênh lệch chất lượng cho việc cắt output. [Số liệu hai lượt](v0154-ab-evidence.json) · [Định tuyến nhánh cắt](../build/v0154-context-ab/early_trim/d1.cap-nhat-gia-hang-loat.s0101__QbVWqGa/agent/routing-audit.jsonl)

### Dự báo thời gian chờ khi chưa đủ dung lượng sau lần hết hạn đầu tiên

`wait_seconds_for()` có thể trả thời gian tới reservation đầu tiên hết hạn. Nếu ngần ấy token chưa đủ cho request mới, `reserve()` sẽ kiểm tra lại và chờ thêm. Fixture với hai reservation 10.000 và 39.000 token dưới trần Pro 50.000 cho thấy một request 20.000 token được dự báo chờ **0,55 s** nhưng thực tế chờ **44,55 s**. Đây là tình huống có thể khiến router chọn Pro dù thời gian chờ thực dài hơn ngưỡng chuyển model. [Fixture có thể tái lập](audit-tools/audit_v0154_results.py)

Trên lượt đối chứng mới, router đã ghi nhận đủ trạng thái mà trace cũ thiếu. Các số lượt dưới đây thuộc lượt mới, không thể dùng để suy ngược quyết định của lượt cũ theo số thứ tự.

| Lượt | Pro dự báo chờ | Swift dự báo chờ | Model chạy | Chờ quota thực | Diễn giải |
|---|---:|---:|---|---:|---|
| T7 | 39,16 s | 0 s | Pro | 39,17 s | Một lỗi ngay trước đó giữ Pro ở bộ chọn thường. Hạn cho quyết định còn 115 s nên nhánh chuyển theo deadline không kích hoạt |
| T9 | 2,47 s | 0 s | Pro | 2,49 s | Dự báo Pro thấp hơn ngưỡng 20 s |
| T10 | 0,58 s | 0 s | Pro | 45,25 s | Chênh lớn giữa dự báo và thời gian thực. Fixture nhiều reservation tái hiện đúng dạng lỗi này |
| T13 | 45,03 s | 0 s | Swift | 0 s | Nhánh chuyển sang Swift hoạt động |
| T15 | 40,86 s | 0 s | Swift | 0 s | Nhánh chuyển sang Swift hoạt động |
| T17 | 35,63 s | 50,64 s | Pro | 35,63 s | Swift cũng đầy quota. Chuyển model trong trường hợp này chưa giúp giảm thời gian chờ |

Lượt gốc `verify_v0154` có lỗi `bash` ở T12, đủ để chặn nhánh chuyển thông thường của T13. T9 và T15 của lượt gốc không có log dự báo quota hoặc đầy đủ cờ ngữ cảnh. Đầu tiên nên sửa phép dự báo để tính thời điểm đủ cả số request, tổng token và token từng tier, rồi mới đánh giá lại ngưỡng định tuyến. [Trace định tuyến mới](../build/v0154-context-ab/control/d1.cap-nhat-gia-hang-loat.s0101__LT9fcNw/agent/routing-audit.jsonl)

## Image Private đã build và chạy offline

| Kiểm tra | Kết quả thực tế |
|---|---|
| Image | `harness:v0.15.4-private-audit`, `linux/amd64`, WORKDIR `/harness`, profile `private` |
| Runtime | Python `3.12.16`, Harbor `0.27.0`, import được `VNPTBuilderHarborAgent` |
| Sandbox | UID/GID `65534`, không mạng, root filesystem chỉ đọc, ghi thử thành công vào `/tmp` và `/work`, giới hạn 2 CPU và 4 GB RAM |
| OCR CPU | Tesseract đọc `HÓA ĐƠN 2026`, RapidOCR đọc `HOA DON 2026` từ cùng ảnh tạo để test |
| Mã trong image | Hash của đủ 59 file package khớp workspace |
| Archive | Một image `linux/amd64`, **670.766.748 byte** khi nén, dưới mức 2 GB |
| SHA-256 archive | `222d7ad5823352441b5d70ec7d2bc26667d8fbe7019bfc85e4ba223aee1e13e3` |

Context build chỉ lấy `Dockerfile`, `pyproject.toml` và file package cần chạy. Phép kiểm Docker xác nhận runtime offline và OCR qua ảnh tổng hợp. Một lượt Private thật vẫn cần runner và proxy của BTC. [Số liệu Docker](v0154-private-image.json) · [Archive cục bộ](../build/v0154-private-audit/image.tar.gz) · [Chương trình kiểm tra](audit-tools/audit_v0154_image.py)
