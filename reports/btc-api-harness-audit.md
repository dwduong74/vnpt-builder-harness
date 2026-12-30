# Kiểm toán API BTC và nguyên nhân Harness hụt điểm

**Ngày đo 26/12/2026 · Track 2 The Builder · Harness hiện tại v0.15.3**

## Kết luận

Gateway BTC trả **HTTP 200 cho 45/45 yêu cầu thử** qua OpenAI SDK và HTTP trực tiếp, gồm đủ ba mô hình, hai chế độ truyền, ảnh, gọi công cụ hai chiều, JSON và suy luận. Trong lần đo này, API thực hiện đúng các phép thử đơn giản. Điểm Public giảm từ **89,5 ở `b0003` xuống 72,5 ở `b0006`** đồng thời với việc đầu vào lượt đầu tăng gần gấp đôi, thời gian hoàn thành trung vị tăng hơn bốn lần và 10 bài mất tệp đầu ra cần nộp. Log `b0006` đo được **196,4 phút chờ quota ở phía Harness, 120 lần gọi hết thời gian chờ và 0 lần HTTP 429**. Chưa có bằng chứng gateway từ chối do vượt hạn mức trong đợt đó.

Lượt chạy mới của `v0.15.3` tái hiện lỗi cập nhật giá. Harness hết giờ sau **569,4 giây**, trong đó **426,1 giây chờ quota cục bộ**, gateway vẫn không ghi nhận timeout hay HTTP 429. Có `answer.json` đúng khung nhưng **không có thay đổi giá được lưu**. Ngược lại, kiểm tra bảng lương từ quy chế BTC cho thấy `b0003` đúng đủ năm khoản tiền ở **1/12 nhân viên**, còn `b0006` và `v0.15.3` đúng **12/12** dù log hai lượt mới báo hết giờ hoặc lỗi xác minh. [Kết quả đối chiếu 100 bài](b0003-vs-b0006.csv) · [Số đo lượt chạy mới](btc-api-evidence.json) · [Kiểm tra workbook](btc-api-payroll.json)

## 1. Phương pháp và giới hạn của bằng chứng

| Nguồn | Dùng để xác nhận | Giới hạn |
|---|---|---|
| Kết quả Portal, 100 cặp task trong hai ZIP | Điểm tổng, trạng thái dừng, thời gian, tệp và thay đổi nghiệp vụ | Portal chỉ cung cấp tổng điểm |
| 45 cuộc gọi qua gateway thật, cấp kết nối bởi `track2`/Harbor | Giao thức, tính năng, mã HTTP, độ trễ và `usage` qua SDK và raw HTTP | Dữ liệu tổng hợp nhỏ, mỗi tổ hợp text hai mẫu SDK và một mẫu raw |
| Chạy lại v0.15.3 qua CLI BTC | Luồng thật từ API, tool, ứng dụng đến artifact | Chỉ task mẫu có điểm verifier cục bộ |
| Tính lại một workbook từ quy chế và dữ liệu public | Độ chính xác của các giá trị lương thực tế | Kiểm tra nghiệp vụ độc lập, không phải bảng điểm Portal |
| Kiểm thử tự động và mô phỏng `MinuteBudget` | Xác nhận các nhánh client và tách tác động quota khỏi độ trễ gateway | Không dùng kết quả mô phỏng để suy ra chất lượng mô hình |

Phép đo dùng cấu hình gateway do Harbor cấp. Tệp số đo chỉ chứa mã trạng thái, thời gian, token và kết quả kiểm tra. Mã nghiệp vụ của Harness và các batch đã nộp được giữ nguyên. Nguồn chính là API v1.2 §§3.1–3.8, 4.1–4.2, hướng dẫn Private §§5–6 và thể lệ công khai. [API v1.2](../../BTC_DOC/v2/VNPT-AI-Hackathon-2026_LLM-API-Integration_v1.2.pdf) · [Hướng dẫn Vòng 2](../../BTC_DOC/v2/Tài_liệu_mô_tả_phương_thức_nộp_bài_Track_2_The_Builder_Vòng_2.pdf) · [Thể lệ BTC](https://vnptai.io/sovereign-intelligence-now)

## 2. Kết quả thật trên API BTC

Từ 14:06 đến 14:08 giờ Việt Nam, Runner chính thức thực hiện tuần tự **1 GET `/v1/models` và 35 POST `/v1/chat/completions`**. SDK đặt `max_retries=0`, gửi cách nhau tối thiểu 4,25 giây, giữ nội dung đối chứng giống nhau giữa hai chế độ text. Tổng `usage` từ 35 POST là **8.635 token**. [Dữ liệu HTTP đã rút gọn](btc-api-live.jsonl)

| Ca đo | Số đạt | Kết quả quan sát |
|---|---:|---|
| Danh sách mô hình | 1/1 | Có đủ Flash, Swift, Pro |
| Text | 12/12 | Cả ba mô hình trả đúng ngày, 136 token vào và 11 token ra ở cả hai chế độ |
| Phát lệnh gọi tool | 7/7 | Sáu ca `auto` trên cả ba mô hình và hai chế độ, một ca `required` trên Swift |
| Đọc kết quả tool | 7/7 | Mỗi kết quả gửi lại bằng `role=tool` với `tool_call_id` tương ứng, câu trả lời cuối khớp dữ liệu tổng hợp |
| Ảnh | 3/3 | Ba mô hình nhận ảnh PNG qua `image_url` và xác định đúng màu |
| Suy luận | 5/5 | Flash/Swift bật `enable_thinking`, Pro nhận `low`, `medium`, `xhigh` và có token suy luận |
| JSON | 1/1 | `response_format=json_object` trên Swift trả JSON đúng kiểu dữ liệu yêu cầu |

### Streaming và thời gian hoàn thành

| Mô hình | Non-stream, trung vị (ms) | Stream đến hết (ms) | Stream chữ đầu (ms) |
|---|---:|---:|---:|
| V Flash | 398,5 | 328,5 | 250,5 |
| V Swift | 398,5 | 390,5 | 289 |
| V Pro | 593,5 | 1.211 | 836 |

Đây là hai mẫu text mỗi ô, độ trễ tính từ lúc SDK gửi yêu cầu. Cả 35 POST có `usage`, gồm mọi ca streaming có `stream_options.include_usage=true`. Tool call phải ghép đủ `arguments` trước khi chạy tool. Agent hiện chờ đọc đến cuối stream để lấy `usage`, vì vậy chữ đầu đến sớm chưa làm vòng lặp hành động kết thúc sớm. Nên giữ `stream=false` mặc định cho bước gọi công cụ và Critic, rồi chỉ bật streaming khi có phép đo đầu-cuối đại diện. Với streaming cần tách thời gian đến chunk đầu, đến nội dung hoặc tool hữu dụng, khoảng trống giữa các chunk và lúc xong toàn bộ. [Client hiện tại](../src/vnpt_harness/llm/gateway.py)

### Suy luận có chi phí trong khi câu trả lời đối chứng giữ nguyên

| Ca không streaming | Token sinh | Token suy luận trong số đó | Thời gian (ms) |
|---|---:|---:|---:|
| Text mặc định cho ba mô hình | 11 | 0 | 297–781 |
| Flash bật suy luận | 531 | 518 | 2.406 |
| Swift bật suy luận | 414 | 401 | 1.641 |
| Pro `low` | 92 | 79 | 1.422 |
| Pro `medium` | 83 | 70 | 1.235 |
| Pro `xhigh` | 102 | 89 | 3.640 |

Mỗi chế độ suy luận chỉ đo một lần trên cùng bài đổi ngày. Các số này chứng minh chi phí suy luận có thể lớn dù đáp án ngắn, chưa đủ xếp hạng các mức suy luận. Theo API v1.2, token suy luận dùng chung `max_tokens` với câu trả lời. Khi gặp `finish_reason=length`, phải phân biệt bị cắt trước khi ra nội dung với việc đơn thuần cần thêm dữ liệu. Với bước thường, giữ tắt suy luận giúp dành ngân sách cho lần lập kế hoạch và phục hồi thực sự cần thiết.

### Đối chiếu qua HTTP trực tiếp

Sau các lượt task thật, gửi thêm **9 POST** bằng `httpx`, dùng JSON trực tiếp thay vì bộ phân tích của OpenAI SDK. Cả 9 trả HTTP 200 và có `usage`, cộng **1.314 token**. Sáu ca text trả cùng đáp án và 147 token mỗi ca. Ba luồng SSE đều có `data: [DONE]`. `json_schema` với trường `verdict` và mảng `defects` trả đúng cấu trúc trên **V Swift (391 ms)** và **V Pro (562 ms)**. Ca V Pro `medium` với `max_tokens=16` trả `finish_reason=length`, nội dung rỗng và **16 token đều là suy luận**. Ca này tái lập trực tiếp giới hạn có thể khiến HTTP 200 vẫn không có nội dung sử dụng được. Tổng hai đợt đo là **9.949 token** trên 44 POST thành công. [Dữ liệu direct HTTP](btc-api-wire.jsonl)

## 3. Đối chiếu Public và mô phỏng hạn mức

| Chỉ số | `b0003` | `b0006` |
|---|---:|---:|
| Điểm Portal | 89,5 | 72,5 |
| `completed` / `timeout` | 96 / 0 | 49 / 44 |
| Trung vị mỗi task | 132,0 s | 561,8 s |
| Trung bình mỗi task | 187,6 s | 428,7 s |
| Tool khai báo ở lượt đầu, trung vị | 10 | 17 |
| Token vào ở lượt đầu, trung vị | 4.417 | 8.789 |
| Lượt Orchestrator Pro có số đo | 1.872 | 1.203 |
| Trung vị / p95 `llm_turn` Pro | 3,69 / 16,56 s | 18,44 / 61,16 s |
| Tổng token thu được từ log | 30,80 triệu | 26,11 triệu |
| Gateway attempts / timeout / HTTP 429 | Không ghi | 1.651 / 120 / 0 |
| Thời gian chờ quota phía client | Không ghi | 11.786,6 s |
| Task yêu cầu tệp nhưng không có tệp không rỗng | 5 | 12 |

`llm_turn.latency_ms` là thời gian quan sát tại Harness. Chỉ số có thể gồm chờ quota và fallback, nên không dùng để gọi là p95 máy chủ. Số 120 lấy từ bộ đếm `timeouts` trong đủ 100 trace. ZIP `b0006` không có số riêng cho `stream_timeouts` và `nonstream_timeouts`, vì vậy không dùng các ước lượng tách hai loại từ kế hoạch cũ làm số đo batch. Tổng token `b0006` thấp hơn trong khi số lượt ghi nhận ít hơn. Nó không cho thấy mỗi task được xử lý tiết kiệm hơn. [Số liệu tổng hợp từ ZIP](btc-api-evidence.json)

### Hạn mức Public có hai tầng

- API v1.2 §3.8 công bố **20 RPM, 200.000 TPM, dùng chung cả ba mô hình và toàn bộ task dùng chung key**. Tài liệu ghi phân bổ Flash/Swift/Pro **80.000 / 66.700 / 53.300 TPM** và **60 / 50 / 40 triệu token mỗi ngày**. Harness Public đặt ngưỡng dè dặt **76.000 / 63.000 / 50.000**, tổng **190.000 TPM**.
- `HarborAgent.run()` tạo một `MinuteBudget` mới mỗi task. Giới hạn cùng key phía gateway là toàn batch. Hai phạm vi này trùng nhau khi chạy tuần tự, nhưng có thể lệch khi tăng `-n`. Mô phỏng 3 task cùng gửi 10 request nhỏ cho thấy ba budget cục bộ cho qua **30/30**, còn một budget dùng chung cho qua **20/30** trong cùng cửa sổ. Mô phỏng cố ý bỏ spacing và không gọi gateway.
- Hướng dẫn Private §6.3 ghi **30 RPM, 300.000 TPM, tối đa 5 request đồng thời**, riêng từng task. Mã hiện tại còn áp trần riêng từng tier ở Private. Những tài liệu đã kiểm tra chưa xác nhận phân bổ TPM theo tier ở Private, vì vậy không dùng giả định này để tính khả năng đạt điểm. Thời gian chờ và thử lại nằm trong hạn 10 phút. HTTP 429, 5xx và lỗi mạng không được BTC chạy lại ở Private.

| Replay kiểm soát, 12 lượt, gateway cố định 5 s/lượt | Chờ quota | Tổng thời gian |
|---|---:|---:|
| Public, Pro, 12k token/lượt | 80,10 s | 140,10 s |
| Public, Pro, 25k token/lượt | 250,25 s | 310,25 s |
| Public, xen kẽ Pro và Swift, 25k/lượt | 80,10 s | 140,10 s |
| Private theo limiter hiện tại, Pro, 25k/lượt | 135,15 s | 195,15 s |

Đổi từ 12k lên 25k token trong replay làm tăng **170,15 giây chờ** dù gateway chạy bằng thời gian. Đây là cơ chế có thể giải thích vì sao khối prompt và tool lớn làm trễ bài mà không sinh HTTP 429. Replay không ước lượng chính xác số điểm mất hoặc mức tải gateway ngày chạy batch. [Limiter hiện tại](../src/vnpt_harness/llm/quota.py)

## 4. Bằng chứng ở cấp task

### A/B trên bài mẫu `d1.tra-cuu-doanh-so.s0001`

Chạy tuần tự cùng mã Harness v0.15.3, cùng môi trường, cùng profile Public. Thay đổi có chủ đích là `VNPT_GATEWAY_STREAM`. Cả hai lượt đều viết kết quả thật và được verifier mẫu BTC trả **1,0**.

| Chế độ | Điểm verifier mẫu | Thời gian | Tệp đầu tiên | API attempts | Token input + output | Chờ quota |
|---|---:|---:|---:|---:|---:|---:|
| Non-stream mặc định | 1,0 | 195,86 s | 174,38 s | 13 | 224.055 | 90,05 s |
| Stream | 1,0 | 279,06 s | 172,17 s | 16 | 349.137 | 84,45 s |

Cả hai lượt có 0 timeout gateway và 0 HTTP 429. Lượt stream ở cặp này chậm hơn **83,20 s** và dùng thêm **125.082 token**, trong khi mốc lưu tệp đầu gần như bằng nhau. Hai lượt có số quyết định khác nhau và chạy ở hai thời điểm, nên chưa thể quy toàn bộ chênh lệch cho giao thức SSE. Số điểm 1,0 thuộc task mẫu và không đại diện cho toàn bộ Public. [Số đo hai lượt thật](btc-api-evidence.json)

### D1 cập nhật giá hàng loạt `s0101`

`b0003` hoàn thành sau **122,8 s**, có `answer.json` và 14 sản phẩm thay đổi. `b0006` hết giờ sau **584,3 s**, đã chờ limiter **182,4 s**, không có tệp và không có thay đổi giá trong `db_diff`. Trong `b0006`, 6/10 lượt gọi `biz_http` ghi lỗi. Hai lần thử ghi bằng `PUT` và `PATCH` trả **501**, một lần `POST` trả **404**, ba lần `GET` cũng trả **404**. Các mã này do ứng dụng nghiệp vụ trả về, tách biệt với API mô hình. Trace nội bộ vẫn đếm một mutation và báo đã đọc lại. Cần kiểm tra đúng action và method mà ứng dụng cung cấp, xác nhận được mã hàng cùng hai trường giá sau khi ghi, rồi dùng artifact cuối để đối chiếu thay đổi thực tế.

Lượt chạy mới `v0.15.3` với non-stream giảm input lượt đầu từ **9.412** xuống **7.303 token**, nhưng vẫn hết giờ sau **569,41 s**. Trong 25 lần gọi, Harness mất **426,079 s** chờ limiter, khoảng **75%** thời gian, và **119,078 s** ở gateway. Gateway ghi **0 timeout, 0 HTTP 429**. Cả 10 request qua `biz_http` đều là `GET`, trong đó hai request nhận 404. Agent thu được `answer.json` với 10 mã khai đổi giá bán và 5 mã giữ giá, nhưng `db_diff` không có cập nhật nghiệp vụ. Đây là bằng chứng trực tiếp rằng giảm input lượt đầu và tắt stream chưa đủ để sửa ca này. Cần dành ngân sách để thực hiện và xác minh thao tác ghi trước khi coi báo cáo kết quả là hoàn thành. [Số đo của lượt Public](btc-api-evidence.json)

### D2 bảng lương `s0100`

| Lượt | Thời gian | Trạng thái nội bộ | Dòng có đủ năm khoản tiền đúng |
|---|---:|---|---:|
| `b0003` | 58,22 s | `completed` | 1/12 |
| `b0006` | 583,00 s | `timeout` | 12/12 |
| Smoke `v0.15.2` | 554,47 s | `completed`, đã xác minh nội bộ | Chưa tính lại trong phép thử này |
| Smoke `v0.15.3` | 195,42 s | `verification_incomplete` | 12/12 |

Đối chiếu kiểm tra sáu cột, đủ 12 mã, kiểu số nguyên và 60 ô tiền. Tính lại độc lập từ `cham_cong.xlsx` và quy chế với 22 ngày chuẩn, hệ số làm thêm 150/200/300%, thử việc 85%, phụ cấp, bảo hiểm, thuế và làm tròn từng khoản. `b0003` đạt 32/60 ô, gồm **1/12 ô làm thêm và 1/12 ô thực lĩnh**. `v0.15.3` lưu tệp đầu ở **138,53 s**, muộn hơn mốc **100,28 s** của `v0.15.2` dù toàn lượt kết thúc sớm hơn. Agent dừng sau khi Critic báo JSON không đóng chuỗi. Lượt này không có timeout gateway hoặc HTTP 429. Lỗi Critic làm mất khả năng tự xác minh, còn giá trị tệp vẫn khớp phép tính độc lập. [Kiểm tra bảng lương](btc-api-payroll.json)

### D3 sửa cấu hình `s0100` và D5 đơn hàng B2B `s0101`

- **D3.** `b0003` xong sau 52,2 s. `b0006` dừng ở 583,0 s, chờ quota 162,3 s. Cả 8 tệp đầu ra giống từng byte giữa hai lượt. Điều này xác nhận trạng thái dừng thay đổi mà tệp vẫn giữ nguyên. Chưa có cơ sở kết luận cả hai tệp bộ cấu hình đều đạt trọn điểm.
- **D5 B2B.** `b0003` hết lượt, chưa có đơn hay kết quả. `b0006` hết giờ nhưng để lại 3 đơn với 9/9 dòng hàng khớp khi đối chiếu, cùng tệp đầu ra. Đây là cải tiến về nghiệp vụ nên giữ khi giảm chi phí điều phối.
- **D4 tài liệu.** Số lượt được Harness xác minh tăng từ 11/16 lên 15/16. `doc_ocr`, `doc_crop`, `doc_table` được gọi lần lượt 206, 77 và 45 lần trong `b0006`. Năm công cụ ít dùng `local_workflow`, `doc_preview`, `doc_search`, `doc_catalog`, `doc_index` chỉ có tổng 6 lần gọi. Có cơ sở để thu gọn schema theo ngữ cảnh và giữ nhóm OCR khi bài có tài liệu.
- **GUI.** Mỗi batch có 23 lượt dùng `desktop_gui`. `b0006` đính kèm 398 ảnh qua tool này, giảm từ 510, nhưng lỗi thao tác tăng từ 7 lên 16. Thời gian trung vị tăng **294,66 → 564,61 s**, số lượt hết giờ tăng **0 → 12**. Giảm số ảnh là một phần của tối ưu. Cần đo thêm số token ảnh thực tế và tỷ lệ thao tác dẫn đến đúng trạng thái ứng dụng.
- **Cụm 10 bài mất tệp.** Cả 10 đều hết giờ, cộng **1.482,9 s** chờ quota cục bộ và **25** timeout gọi gateway. Hai bài GUI D2 chưa cập nhật được dữ liệu. Một bài rà soát D3 có **0 s** chờ quota nhưng **390,6 s** ở gateway và bốn timeout. Bài công tác phí D6 `s0103` có **411,2 s** chờ quota và **0** timeout gateway. D6 lưu được bốn thay đổi ứng dụng, nhưng lệnh `write_file` cuối không xác nhận tệp trong `/app/output`. Manifest báo thu thập thư mục thành công và thực tế không có tệp ở đó.

## 5. Các điểm nên sửa trước khi đánh giá bản tiếp theo

| Ưu tiên | Cơ chế | Kiểm chứng khi sửa |
|---|---|---|
| P0 | Cất tệp đầu ra và xác nhận được thay đổi nghiệp vụ sớm. Mốc `wrapup` v0.15.3 là 520 s, chỉ còn khoảng 65 s trước khi Harness tự dừng | Đo `first_output_saved_s`, đọc lại thay đổi, kiểm tra 10 task từng mất tệp và đối chiếu chất lượng, không dùng `completed` làm điều kiện duy nhất |
| P0 | Giới hạn schema và lịch sử theo nhu cầu, định tuyến bước thường sang Swift khi Pro phải chờ lâu. Với Public chạy song song, quota key phải được điều phối chung ngoài từng task | Đo input lượt đầu, tổng quota wait, số bước hữu ích hoàn thành và đầu ra trên cùng tập bài. Tái lập 20 RPM trên một key với nhiều task bằng test scheduler cục bộ |
| P1 | Tách lỗi giao thức của Critic khỏi lỗi artifact. `json_schema` đã đạt với mẫu ngắn trên Swift và Pro. Cần thử trên bằng chứng thật của Critic và ưu tiên kiểm tra dữ liệu cấu trúc bằng mã | Với bảng lương, kết quả phải đủ 60/60 ô đúng. Lỗi phân tích JSON chỉ được ghi là chưa đủ bằng chứng, tránh kéo theo làm lại artifact hợp lệ |
| P1 | Điều phối retry theo thời gian còn lại, loại lỗi và thời điểm sớm nhất có thể thử lại. SDK đã đặt retry bằng 0, nhưng lớp Harness vẫn tự retry, tối đa 2 attempt cho Pro và 6 cho tier khác | Ghi rõ mode, tier, attempt, mã HTTP, thời gian quota, gateway, backoff, `finish_reason` và nguồn `usage`. Kiểm 429, 500 do tham số, 503, mất kết nối và timeout qua fixture; không cố tạo tải lỗi lên gateway thật |
| P1 | Xác thực image Private cùng bố cục chính thức. Dockerfile hiện có WORKDIR cuối `/app`, mã ở `/opt/vnpt-builder-harness/src`, chưa pin Harbor 0.27.0 và không đặt profile Private | Chạy import đúng `agent_import_path` với Python 3.12, Harbor 0.27.0, uid 65534 và filesystem chỉ đọc. Kiểm tra cấu hình quota 30/300k của task, đường dẫn ghi `/tmp`, `/work`, logs và cơ chế định tuyến theo model ID |

Vòng 1 chấm 100% theo độ chính xác của kết quả công khai. Vòng 2 dành 70 điểm cho độ chính xác, 20 cho ổn định qua ba lượt và 10 cho hiệu quả token. Giảm token có giá trị khi vẫn hoàn thành đúng. Không có điểm chi tiết từng task trên Portal để phân bổ chính xác 17 điểm chênh lệch giữa hai batch. [Tiêu chí BTC](https://vnptai.io/sovereign-intelligence-now)

## 6. Tái lập

Chạy từ `C:\project\VNPT_AI\vnpt-builder-harness`. Các chương trình kiểm toán nằm dưới `reports/`, ngoài thư mục mã Harness được đóng gói. Bộ kiểm thử hiện tại đạt **300/300**, bao gồm **32 ca** liên quan gateway, quota và điều phối được chạy riêng.

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe reports/audit-tools/audit_btc_evidence.py --output reports/btc-api-evidence.json
.\.venv\Scripts\python.exe reports/audit-tools/audit_btc_payroll.py --output reports/btc-api-payroll.json
```

Phép đo API dùng `track2 run -p tasks/public/d2.bang-cong-luong.s0100 -n 1 --agent-import-path audit_btc_harbor:BTCApiAuditAgent` trong kit. Đặt `reports/audit-tools` trên `PYTHONPATH` và dùng thư mục job mới. Đổi lớp thành `BTCApiWireAuditAgent` cho phép thử HTTP trực tiếp. Hai agent đo API chỉ dùng chuỗi kiểm thử tổng hợp, còn task bảng lương dùng để khởi tạo môi trường. Chạy A/B trên `tasks/examples/d1.tra-cuu-doanh-so.s0001` với `vnpt_harness.harbor_agent:VNPTBuilderHarborAgent` và `VNPT_GATEWAY_STREAM=false`, sau đó `true`. Các lượt chẩn đoán nằm ngoài batch chấm điểm. [Chương trình đo](audit-tools/audit_btc_api.py) · [Adapter Harbor](audit-tools/audit_btc_harbor.py)
