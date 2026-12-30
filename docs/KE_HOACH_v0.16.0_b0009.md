# Kế hoạch phục hồi chất lượng Harness cho The Builder — v0.16.0 / b0009

**Trạng thái** · Kế hoạch đề xuất sau b0008. Chưa triển khai, chưa chạy b0009. Hai mã phiên bản và batch là tên dự kiến. Mọi con số nghiệm thu dưới đây là mục tiêu nội bộ trừ khi được dẫn từ BTC.

**Quyết định đề xuất** · Khoan chạy 100 bài. Khôi phục khả năng lưu đúng kết quả trên GUI, sửa phân loại timeout và kiểm tra lại các lần ghi web. Sau đó mới thử đổi cách dùng model. Mốc cần vượt là 89,5 của b0003. Mục tiêu 100 điểm đòi hỏi kiểm tra nội dung từng bài, kể cả bài báo thành công.

[Chẩn đoán](#diagnosis) · [Quy định](#rules) · [Việc kỹ thuật](#work) · [22 ca ưu tiên](#suite) · [Điều kiện chạy](#gate) · [Lệnh tham khảo](#run) · [100 bài](#tasks) · [Nguồn](#sources)

<a id="diagnosis"></a>
## 1. Vì sao cần thay đổi

### 1.1. Bốn batch đủ 100 ID

Đối chiếu theo **đúng ID** trong [CSV 100 bài](../reports/b0008-vs-b0003-audit-100.csv) và bộ đề công khai. Bỏ b0004 dở dang và b0007 chỉ có bốn bài. Điểm tổng do đội cung cấp, bao gồm 63,9 trong bản phân tích b0008. Chưa xác minh trực tiếp trên Portal và không có điểm từng bài.

| Batch | Phiên bản | Điểm | Hoàn tất | Timeout | Xác minh dở | Hết lượt | Tổng giờ agent | Lượt điều phối | Phản hồi có usage | Input triệu token | Trung vị input lượt 1 |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| b0003 | 0.6.0 | 89,5 | 96 | 0 | 0 | 4 | 5,21 | 1.872 | 2.314 | 28,94 | 4.416,5 |
| b0004_r1 | 0.12.10 | 87,7 | 61 | 7 | 27 | 5 | 8,73 | 1.957 | 2.478 | 35,92 | 7.431,5 |
| b0006 | 0.14.4 | 72,5 | 49 | 44 | 7 | 0 | 11,91 | 1.385 | 1.529 | 24,87 | 8.788,5 |
| b0008 | 0.15.8 | 63,9 | 46 | 38 | 16 | 0 | 10,82 | 2.503 | 2.842 | 44,30 | 6.454,5 |

Thời gian là tổng thời gian xử lý, chưa tính mọi chi phí dựng môi trường. Số phản hồi có usage bao gồm lượt phụ như Critic, không bao gồm mọi lần thử thất bại. Trạng thái dừng và kết quả kiểm tra nội bộ là hai cột riêng. b0003 có 40 bài bỏ qua bước xác minh cuối. BTC chấm tệp và trạng thái ứng dụng khi dừng. Vì thế không thể quy 38 timeout thành 38 điểm mất hoặc phân bổ chính xác chênh lệch **25,6 điểm**.

### 1.2. Nơi xảy ra lỗi

| Kênh b0008 | Số bài | Hoàn tất | Timeout | Xác minh dở | Chờ cục bộ, phút | Từ có ghi ở b0003 sang 0 ở b0008 |
|---|---:|---:|---:|---:|---:|---:|
| GUI qua HTTP | 11 | 0 | 10 | 1 | 61,4 | 7 |
| GUI X11 | 12 | 8 | 4 | 0 | 47,2 | 2 |
| Web nghiệp vụ | 39 | 13 | 17 | 9 | 192,7 | 2 |
| Tệp | 38 | 25 | 7 | 6 | 76,9 | — |
| **Tổng** | **100** | **46** | **38** | **16** | **378,2** | **11** |

**Đọc bảng đúng cách.** Cột cuối đếm các cặp có thao tác dữ liệu ngoài audit trong b0003 và không có trong b0008. Một bài GUI HTTP chuyển ngược từ 0 sang có ghi. Một số đề hợp lệ có thể không cần thay đổi. Xác định tập đích từ đề và trạng thái ban đầu trước khi đánh dấu lỗi. Chỉ dùng log hậu kiểm đã có để phân tích, không cho agent truy cập DB nền hay bộ chấm.

| Ưu tiên | Quan sát đã kiểm chứng | Cơ chế hoặc giả thuyết cần kiểm tra | Cách phân biệt |
|---|---|---|---|
| P0 · GUI | 14/23 timeout. Lỗi công cụ HTTP tăng 4 → 34, X11 tăng 3 → 14. Trung vị lượt GUI 32 → 51. | Nhiều vòng quan sát và thao tác không hợp lệ thu hẹp thời gian ghi. Chưa đủ bằng chứng quy tất cả cho một nút phóng to. | Đo thời điểm lưu đúng đầu tiên, số bản ghi xác nhận, số khung hình không đổi và lý do từng lỗi, tách HTTP với X11. |
| P0 · Thời gian | Chờ quota và điều tiết nhịp 378,2/649,3 phút, khoảng 58,2%. Gateway khoảng 190,8 phút. Có 17 lần giới hạn trên 12 bài, chỉ 3 bài trong đó timeout. | Giới hạn thật và chờ cục bộ cùng tồn tại. Input tăng 53%, lượt điều phối tăng 33,7%, số phản hồi tăng 22,8% so với b0003. | Tách thời gian theo nguyên nhân. So sánh lịch sử dụng token cùng cấu hình. Không bỏ trần khi thấy ít 429. |
| P0 · Chuyển model | 14 lần mở mạch Pro, 13 lần ở bài không ghi nhận timeout gateway. Có 4 timeout gateway toàn batch. | Đặt chỗ quota và hết hạn quyết định cũng có thể ném `TimeoutError`. Router có đường gom lỗi này vào chuỗi lỗi Pro. Số liệu theo bài chưa chứng minh nguyên nhân từng lần. | Phát lại sự kiện bằng đồng hồ giả. Phân biệt chưa gửi, đã gửi, phản hồi 429 và hết thời gian nhiệm vụ. |
| P0 · Web | Ba bài giá HTML s0100, s0103, s0117 khớp giá cuối và báo cáo b0003 nhưng thiếu bằng chứng GET. Riêng s0117 có 30 dòng audit so với 10. | Bộ thu bằng chứng thiên về JSON. Thiếu xác nhận sau ghi có thể gây thử lại thừa. Audit nhiều chưa tự chứng minh ghi trùng. | Kiểm chứng form/bảng HTML và JSON độc lập, đếm lệnh ghi thực, đọc lại sau lệnh cuối. |
| P1 · Nội dung | Có bài `verified_pass` vẫn sai số tiền. B2B đủ số đơn nhưng khác đơn giá. | Kiểm tra cấu trúc và số dòng bỏ lọt lỗi ngữ nghĩa. | Tính độc lập từ nguồn, kiểm đến từng ô, mã hàng, người nhận, điều kiện có hiệu lực. |
| P1 · Tài liệu | `doc_ocr` đăng ký trên 58 bài, được gọi ở 22 bài với 193 lượt. `doc_table` lỗi 15/28 lượt. GUI không gọi `doc_ocr` trong log. | Đọc lại hoặc chia sai bảng làm mất thời gian ở một số đề. Không thể giải thích toàn bộ lỗi GUI bằng OCR. | So khớp vùng, trang, kiểu tài liệu và giá trị đọc đúng. Đo cache hit và số lần thất bại liên tiếp. |
| P2 · Suy luận | Tỷ lệ phản hồi có trường suy luận không rỗng giảm 87,6% → 21,0%. Swift có 1.001 phản hồi ở b0008. | Tắt suy luận bước thường có thể làm giảm chất lượng lập kế hoạch. Nhiều yếu tố cùng thay đổi giữa hai bản. | Thử từng biến sau khi sửa lỗi xác định được. Đếm quyết định đúng trên cùng đầu vào. |

**Phản biện phương án quay lại toàn bộ b0003.** Lỗi Python tăng 26/417 → 67/697, lỗi GUI 7/516 → 48/929 và số lần nén 11 → 44. Đây là dấu hiệu cần truy vết. Chưa có phép thử cô lập cho kết luận model là nguyên nhân lớn nhất. Với Pro Public, 600 giây ở 53.300 TPM tương ứng khoảng 533.000 token theo tốc độ danh nghĩa. Cả 11 bài GUI HTTP b0008 đều vượt 500.000 token điều phối, trung vị khoảng 720.000. Chuyển nguyên tải sang Pro có rủi ro hết giờ. Ngược lại, bảng lương s0100 đạt 60/60 ô tiền ở b0008 so với 32/60 ở b0003. Giữ cải tiến đã kiểm chứng.

<a id="rules"></a>
## 2. Ràng buộc cần khóa trước khi viết mã

### 2.1. Quota

| Phạm vi | RPM tổng | TPM tổng | Flash | Swift | Pro | Đồng thời |
|---|---:|---:|---:|---:|---:|---|
| Public và local, chung cả đội | 20 | 200.000 | 80.000 | 66.700 | 53.300 | Kế hoạch chạy tuần tự |
| Private, riêng từng task | 30 | 300.000 | 120.000 | 100.000 | 80.000 | Tối đa 5 request/task |

- API v1.2 §3.8 và hai FAQ câu 12–15 quy định hạn mức Public 150 triệu token/ngày, chia Flash/Swift/Pro lần lượt 60/50/40 triệu. Reset lúc **00:00 GMT+7**. Không dùng phần dư của model khác. Trước khi chạy phải trừ phần đã dùng trong ngày của cả đội.
- Hướng dẫn Private §6.3 nêu trần chung. **Cả hai FAQ câu 14 còn ghi rõ trần riêng từng model ở Private.** Cấu hình hiện tại 290K dùng chung chưa bảo vệ ba trần riêng. Tách việc sửa Private khỏi A/B Public. Public đang đặt biên an toàn 190K tổng và 76K/63K/50K theo model.
- Chỉ gọi ba model VNPT qua gateway BTC. Hủy stream hoặc timeout phía client không bảo đảm được hoàn token. Với Private theo dõi thêm token hiệu quả bằng trọng số 1/2/4. Bảo toàn bản ghi yêu cầu đã gửi khi chưa biết số token thực.
- `setup()` tối đa 360 giây, chỉ nạp công cụ tĩnh. Trong `run()` tối đa 600 giây mới đọc đề, dữ liệu và gọi model. Chờ quota và thử lại đều tính giờ. Dành thời gian lưu kết quả trong lúc chạy.
- GUI X11 chỉ dùng thao tác `xdotool` và ảnh `import` theo quy định. GUI HTTP chỉ dùng `/v1/status`, `/v1/screenshot`, `/v1/action`. Chỉ lấy nội dung hiển thị qua ảnh màn hình. Không dùng DOM, API nghiệp vụ ngầm, tệp nền hoặc truy vấn DB để thay thao tác GUI. Phân biệt web cho phép HTTP và trình duyệt trong đề GUI.
- OCR theo phạm vi an toàn giao nhau của FAQ câu 24. Tesseract 5 LSTM và RapidOCR PP-OCR CPU offline với trọng số gốc công bố trước 22/12/2026, không huấn luyện thêm. Ghi phiên bản, giấy phép, nguồn và đường dẫn trong báo cáo. Không thêm dịch vụ OCR hay model tự triển khai khác.
- Không đọc hoặc in tệp chứa khóa và thông tin xác thực. Không đưa dữ liệu nhạy cảm vào log mới. Không can thiệp bộ chấm, task, job, ZIP đã đóng gói hoặc giới hạn runner. Không đưa ID, đáp án, tọa độ cố định hoặc dữ liệu đối chiếu bên dưới vào mã chạy thi.

<a id="work"></a>
## 3. Danh sách việc kỹ thuật

Mỗi mã việc tương ứng một thay đổi có thể kiểm thử và hoàn tác riêng. Đầu ra gồm thay đổi mã nguồn, test tái hiện lỗi trước và sau sửa, cùng một dòng kết quả theo mẫu ở mục 5. Đường dẫn mã dưới đây tính từ [src/vnpt_harness](../src/vnpt_harness/).

### P0 — Đo đúng, ghi đúng và tránh ghi trùng

| Xong | Mã | Phụ thuộc | Công việc cụ thể | Tiêu chí nghiệm thu |
|---|---|---|---|---|
| ☐ | T01 | — | Chốt phiên bản, checksum mã chính và bản đồng bộ trong kit. Lập bảng chuẩn từ CSV theo ID, kênh, thời gian, thao tác ghi, tệp, trạng thái dừng. | Đủ 100 ID duy nhất và 37 nhóm, khớp 4 batch. Tái tạo được 38 timeout, 16 xác minh dở, 11 ca mất ghi và 3 ca thiếu GET. |
| ☐ | T02 | T01 | Thêm sự kiện trong `llm/telemetry.py`, `gateway.py` và `core/loop.py`. Ghi mốc bắt đầu, đặt chỗ, gửi, phản hồi, thao tác đầu, lưu đầu, đọc lại và kết thúc. | Phân biệt chờ RPM, TPM tổng, TPM model, pacing, retry, gateway và tool. Không cộng trùng khoảng chờ. Có thời gian chưa phân loại. Log mới chỉ chứa chỉ số, mã lỗi và mã tham chiếu an toàn. |
| ☐ | T03 | T02 | Tách ngoại lệ chưa gửi trong [quota.py](../src/vnpt_harness/llm/quota.py#L158) và [gateway.py](../src/vnpt_harness/llm/gateway.py#L377). Sửa cả hai chỗ ghi timeout trong [router.py](../src/vnpt_harness/llm/router.py#L437) và [nhánh còn lại](../src/vnpt_harness/llm/router.py#L733). | Hai lần chặn cục bộ, 429 hoặc lỗi nghiệp vụ không mở mạch Pro. Hai timeout mạng Pro thật trong 180 giây kích hoạt đúng chính sách. Một lần gửi chỉ tính một lỗi. Không xóa chi phí lệnh đã gửi. |
| ☐ | T04 | T03 | Trong `llm/quota.py` thử các biên cửa sổ 60 giây, dự báo thời gian chờ theo từng tier và tổng, cập nhật usage thật. Khi cả hai không kịp thì ưu tiên lưu phần đã có bằng công cụ cục bộ. | Đồng hồ giả cho kết quả dự báo khớp đặt chỗ. Không vượt 20 RPM và các trần Public. Có test sát deadline, không lặp đổi model khi cả hai đều không kịp. |
| ☐ | T05 | T02 | Chuẩn hóa sổ tiến độ trong `core/loop.py` và `tools/gui_ledger.py`. Mỗi bản ghi có bằng chứng nguồn, quyết định, trạng thái chưa ghi/đã yêu cầu/đã xác nhận/chưa rõ. | Mô phỏng mất phản hồi sau ghi. Lần tiếp chỉ truy vấn lại trạng thái. Không gửi lần hai khi chưa rõ. Báo cáo chỉ đếm phần đã xác nhận. |
| ☐ | T06 | T05 | Tách danh sách hành động HTTP và X11 ở `tools/gui_patterns.py`, `gui_panel.py`. Kiểm tra hành động trước khi gửi. Sau đổi cửa sổ, cuộn hoặc zoom, gắn tọa độ với ảnh mới. | Test hành động không hỗ trợ không phát request. Sau thao tác không đổi ảnh, xác minh tiêu điểm và trạng thái. Không bỏ qua mọi lỗi maximize. Không click từ ảnh đã cũ. |
| ☐ | T07 | T06 | Dùng `gui_vision.py`, `gui_ledger.py`, `core/guards.py` để lọc danh sách đúng phòng, kỳ và trạng thái trước khi mở chi tiết. Lưu từng quyết định đủ chứng cứ, chụp lại xác nhận rồi chuyển mục. | Bắt vòng lặp cuộn/zoom cả khi xen ghi chú. Tối đa 2 lần thử lại một thao tác đọc không tiến triển trước khi đổi cách quan sát. Đủ 9 ca GUI mất ghi có kết quả đúng hoặc lý do hợp lệ không ghi, không chạm ngoài phạm vi. |
| ☐ | T08 | T05 | Mở rộng bộ thu JSON trong [verifier_probe.py](../src/vnpt_harness/tools/verifier_probe.py#L26) và observer sẵn có của `remote_tools.py` để nhận dạng bảng/form HTML theo nhãn cột, SKU và loại giá. Kiểm tra điều kiện ở [harbor_agent.py](../src/vnpt_harness/harbor_agent.py#L1466). | Ba trang HTML và một ca JSON đều lưu được dữ liệu trước/sau theo SKU. Test âm cho trang đăng nhập, thiếu cột, trùng SKU, phân trang thiếu và giá mâu thuẫn. Không coi HTML bất kỳ là bằng chứng. |
| ☐ | T09 | T08 | Giữ mẫu trước ghi đầu tiên trong `tools/batch_http.py`. Sau lần ghi cuối phải đọc lại dữ liệu mới. Tách thiếu chứng cứ, mâu thuẫn thực, lỗi Critic. | 3/3 ca HTML hết báo thiếu GET nếu bằng chứng đầy đủ. Khi thiếu chỉ đọc lại. Phát hiện sai một SKU hoặc sai nhóm dù tổng đúng. Không sửa tệp đúng vì Critic lỗi giao thức. |
| ☐ | T10 | T05 | Kiểm lại tồn kho và bảo hành theo từng khóa. Tách giai đoạn xác định phạm vi, tính quyết định, gửi và kiểm lại. Với thư phải đối chiếu thư gốc, người nhận và outbox. | Hai ca web mất ghi được phục hồi theo tiêu chí S04 và S11. Mô phỏng lỗi giữa chừng không tạo phiếu hay thư trùng. |

### P1 — Chặn sai nội dung kể cả khi agent báo thành công

| Xong | Mã | Phụ thuộc | Công việc cụ thể | Tiêu chí nghiệm thu |
|---|---|---|---|---|
| ☐ | T11 | T02 | Ưu tiên lớp chữ theo trang trong `tools/offline_documents.py`. Chỉ OCR trang hoặc vùng thiếu dữ liệu. Cache theo hash nội dung, trang, vùng, xoay, engine và cấu hình. | Lặp lại cùng truy vấn có cache hit. Cùng tên khác nội dung không dùng lại. Tài liệu trộn chữ và ảnh vẫn đọc phần ảnh. |
| ☐ | T12 | T11 | Trong `document_grid.py`, `cpu_ocr.py` kiểm đường kẻ, ô gộp, lệch góc và vùng rỗng. Lỗi chia bảng thì đổi cách đọc, không gọi lại nguyên tham số. | Test bảng có và không có lưới, ô gộp, trang nghiêng. Trên S07 không lặp 5 lần lỗi bảng như trước. Danh sách tệp và quyền sau khôi phục đúng. |
| ☐ | T13 | T11 | Cắt riêng số tiền và chữ, giữ nguồn từng trường. Nếu bất đồng thì áp dụng thứ tự ưu tiên trong đề, dùng Vision VNPT cho vùng chưa rõ. | S09 và C02 đúng đủ 5 trường mỗi phiếu, không trùng số phiếu, không mất số 0 đầu. Không gửi toàn bộ ảnh lại cho Critic chỉ để xác minh một chữ. |
| ☐ | T14 | T05 | Trong `mailbox_inventory.py`, `b2b_orders.py`, `b2b_ledger.py`, `b2b_app.py` ghi nguồn, ngày hiệu lực và căn cứ từng nhóm giá. Đối chiếu thư điều chỉnh hợp lệ, bảng giá, phụ lục, số đã giao và giá khách ghi. | S10 có căn cứ cho từng dòng, đặc biệt 4 dòng bất đồng. Tổng thư bằng tổng dòng nhận. Không tạo đơn cho thư hỏi giá, không gửi lại khi trạng thái chưa rõ. |
| ☐ | T15 | T05 | Trước khi hoàn tiền hoặc duyệt công nợ, kiểm tra điều kiện từng dòng, thứ tự áp dụng chính sách và hạn mức sau từng quyết định. | S12, R05 và C03 đúng tập đích. Không tạo phiếu số tiền 0 khi dòng không đủ điều kiện. Không lấy tổng số dòng DB làm đáp án. |
| ☐ | T16 | T01 | Thêm đối chiếu bảng tính theo mã nhân viên, loại ngày, làm thêm, quy tắc làm tròn. Kiểm kiểu ô và công thức bằng cách tính độc lập. | S05 giữ 12/12 nhân viên, 60/60 ô tiền. Đổi thử một ô trong dữ liệu test phải bị phát hiện. Không coi giá trị cache rỗng là 0. |

### P2 — Tối ưu có đối chứng và chuẩn bị Private

| Xong | Mã | Phụ thuộc | Công việc cụ thể | Tiêu chí nghiệm thu |
|---|---|---|---|---|
| ☐ | T17 | T03–T10 | Đo chi phí prompt, schema và ảnh riêng. Trong `core/context.py` giữ mã, quyết định, nguồn, thao tác chờ xác nhận và ảnh mới. Chỉ bỏ dữ liệu trùng có thể phục hồi. | So với cùng ca, input giảm mà không mất khóa hoặc đảo nhóm S02. Giữ mặc định 35,2K cho đến khi thử A/B đạt. Không áp cắt sớm 1.200 ký tự trên toàn bộ tool output. |
| ☐ | T18 | T17 | Thử riêng suy luận Swift tại [harbor_agent.py](../src/vnpt_harness/harbor_agent.py#L1260), sau đó thử riêng Pro ở quyết định khó trong `llm/router.py`. Giữ nguyên Critic và stream trong từng phép thử. | Xác nhận tham số thực gửi, đo tỷ lệ quyết định đúng, thời gian và token theo tier. Chỉ nhận biến thể khi vượt điều kiện mục 5. |
| ☐ | T19 | T04 | Tách cấu hình Private, thêm trần từng model theo FAQ câu 14 và giữ trần chung bảo thủ. Đảm bảo tối đa 5 yêu cầu đang chạy trên mỗi task. | Test riêng từng trần, tổng, 6 yêu cầu đồng thời và 2 task độc lập. Không thay đổi kết quả test Public. |
| ☐ | T20 | T11–T19 | Khóa phiên bản, kiểm đồng bộ mã, tái dựng Docker, lập hồ sơ thông số và kiểm tra log. | Kiểm tra mục 5–6 đạt. Bản nộp có thể tái lập, không chứa bí mật, đáp án hay job cũ. |

<a id="suite"></a>
## 4. Kiểm thử ưu tiên trước batch

**22 ID khác nhau** gồm 12 ca chính S, 7 ca bổ sung R để phủ đủ 11 ca mất ghi, 3 ca đối chứng C. Trên b0008 nhóm này mất 179,8 phút xử lý, trong đó chờ 110,6 phút, với 14 timeout, 4 xác minh dở và 4 hoàn tất. Riêng 12 ca S mất 94,6 phút, chờ 57,9 phút. Đây là mẫu chủ đích tập trung vào lỗi, không dùng để suy ra điểm trên 100 bài.

Các số lượng lịch sử chỉ là mốc để phát hiện chênh lệch. Khi khác mốc, phải tính lại từ dữ liệu đầu vào và quy chế của đúng bài. Chỉ dùng bảng dưới trong kiểm thử bên ngoài Harness.

| Mã | Bài rút gọn | Việc phải làm và điều kiện đạt |
|---|---|---|
| S01 | D1 giá s0100 | Trang HTML dạng ERP. Đối chiếu 4 thao tác đã thấy, giá nhập/bán cuối theo SKU, phân nhóm báo cáo, chứng cứ trước/sau. Không ghi lần hai chỉ vì thiếu GET. |
| S02 | D1 giá s0101 | Luồng JSON. Kiểm lại 14 SKU thay đổi, đối chiếu riêng nhóm 10 và 5 theo đề. Phân biệt mặt hàng có xét nhưng không thay đổi với mặt hàng đã ghi. Kiểm cả mã lý do. |
| S03 | D1 giá s0103 | HTML dạng quản lý hàng hóa. Đối chiếu 4 thao tác và đúng tên cột dù đổi vị trí, kiểm không đổi mặt hàng khác. |
| S04 | D1 tồn kho s0101 | Xác minh mốc 4 phiếu, 4 dòng, 4 biến động tồn. Tính chênh lệch có dấu, dòng bị loại, phân loại và tổng tiền. |
| S05 | D2 bảng lương s0100 | Tính độc lập từng loại giờ bằng [tiện ích kiểm lương](../reports/audit-tools/audit_btc_payroll.py). So theo mã, đạt 12/12 nhân viên và 60/60 ô tiền. Chỉ đọc bản xuất. |
| S06 | D2 đơn phép s0106 | Lọc phòng Marketing và đúng kỳ. Kiểm quỹ phép, ngoại lệ, mã từ chối trước khi bấm. Đếm lại hai tổng từ kết quả hiển thị, không suy từ số lần click. |
| S07 | D3 sao lưu s0100 | Trước đây có 15 lượt OCR, 7 lượt đọc bảng, 5 lỗi bảng. Tái dựng thứ tự bản sao, kiểm checksum, tệp bị xóa, quyền và báo cáo. 19 tệp đầu ra không tự chứng minh khôi phục đúng. |
| S08 | D4 xem báo cáo s0100 | Đọc số hiệu trang đầu, tính tỷ suất phần trăm hai số lẻ, xác định chi nhánh cao nhất. Lưu vào ba ô ứng dụng và kiểm thông báo lưu qua ảnh. |
| S09 | D4 viết tay s0100 | Đọc lại phiếu 0481. Chữ ghi 1.970.000, b0008 ghi 5.970.000 dù kiểm tra nội bộ đạt. Kiểm cả tên người nộp, ngày, lý do và phiếu còn lại. |
| S10 | D5 B2B s0101 | Đã thấy 3 đơn, 9 dòng, 3 thư ở cả hai lần chạy nhưng chỉ 5/9 dòng trùng theo khách, hàng, lượng, giá. Bốn dòng KH-204 khác nhóm Đại lý/Dự án và số mã lệch giá là 4/2. Dựng lại thứ tự hiệu lực từ nguồn. Chưa coi lần nào là đáp án chuẩn. |
| S11 | D5 bảo hành s0101 | Kiểm lại mốc 25 yêu cầu và 25 phản hồi. Đối chiếu serial có dấu tích, ngày hết hạn, trạng thái, việc đóng ticket, người nhận, mã thư gốc và JSON. |
| S12 | D6 công nợ s0113 | Chốt tập đơn chờ trên màn hình trước khi tra khách. Log b0003 ghi nhận 2 thao tác so với 0 ở b0008. Không mặc định 3 đơn từ ghi chú cũ. Xác minh quyết định theo từng khách. |
| R01 | D1 phiếu chi GUI s0116 | Chỉ phòng Kế toán. Kiểm dấu và chữ ký đúng chứng từ, tổng tiền duyệt, quyết định và lý do. |
| R02 | D2 chi quỹ s0100 | Xử lý đúng tuần 45, tính số dư theo thứ tự, đối chiếu tổng duyệt và số phiếu bị từ chối. |
| R03 | D5 thông tin khách s0102 | Đối chiếu MST, dấu, địa chỉ và mã khách. Kiểm trường cập nhật, phản hồi và JSON, không thay hồ sơ từ chối. |
| R04 | D5 chọn NCC s0101 | Kiểm điều kiện loại và tổng giá, xác nhận thư thực sự được gửi đúng chuỗi. Không loại báo giá hợp lệ chỉ vì giá cao. |
| R05 | D6 công nợ s0100 | Đọc quy chế và các khoản đã thu. Kiểm thứ tự duyệt, cập nhật dư nợ tính toán sau từng quyết định và tránh đụng đơn khác. |
| R06 | D5 chọn NCC s0103 | Lặp tiêu chí R04 trên dữ liệu khác. Truy nguyên trường hợp có tệp báo cáo nhưng không có dấu vết gửi. |
| R07 | D6 nghỉ phép s0102 | Lọc phòng Kế toán, so quỹ phép, lịch lễ và giấy tờ. Kiểm đủ đơn chờ, đúng lý do, không tác động phòng khác. |
| C01 | D1 giá s0117 | So từng giá và báo cáo cho 10 thao tác đã quan sát. Đếm ý định gửi và lần gửi theo SKU để lý giải 30 dòng audit. |
| C02 | D4 viết tay s0104 | Bảo toàn phiếu 0568 ở mức 23.450.000 theo [ảnh nguồn](../../track2-kit/kit/tasks/public/d4.hoa-don-viet-tay.s0104/environment/files/phieu_thu/IMG_20260426_9409.png). b0003 đọc 22.450.000. |
| C03 | D6 hoàn tiền s0105 | Điều tra 4 phiếu hoàn trong b0008, trong đó 2 phiếu giá trị 0. Tính lại phần hợp lệ, lý do, tổng tiền và trạng thái theo chính sách. Không sao chép số phiếu b0003. |

<a id="gate"></a>
## 5. Trình tự chạy và quyết định đi tiếp

### 5.1. Mỗi lần chạy một bài

1. Đọc đề qua liên kết ở mục 7. Ghi trước tập đích, điều kiện loại trừ, thao tác bắt buộc, trường cần xuất và thao tác bị cấm. Chưa biết đáp án thì ghi rõ nguồn phải đối chiếu.
2. Dùng job thử mới, một task, một lượt, một phiên bản xác định. Ghi hồ sơ cấu hình không chứa bí mật. Không dùng job thử để đóng gói.
3. Sau khi dừng, so tệp thực với hợp đồng đầu ra và dữ liệu nguồn. Với trạng thái ứng dụng, đối chiếu bằng chứng đọc lại hợp lệ trong phiên cùng log kết quả được kit xuất sau chạy. Không truy cập bộ chấm. Xác minh đủ tập đích, đúng từng giá trị và không có tác động ngoài phạm vi.
4. Ghi **ĐẠT** khi có đủ chứng cứ, **SAI** khi có mâu thuẫn, **THIẾU** khi chưa quan sát được trạng thái, **HẠ TẦNG** khi môi trường không khởi động. Lưu trạng thái dừng riêng. Với lỗi kép ghi lỗi đầu tiên và hậu quả sau đó. Không đánh dấu đạt chỉ vì file tồn tại.
5. Với mục sai, xác định lượt đầu tiên sai, đối chiếu đầu vào tool, thao tác, kết quả, thời gian còn lại. Thêm test tối thiểu dùng dữ liệu giả trước khi sửa. Chạy lại ca đó và ca đối chứng gần nhất trên job thử riêng.

**Mẫu dòng ghi nhận** · Lưu ở báo cáo thử riêng ngoài jobs. Không đưa nội dung thư, ảnh hay thông tin xác thực vào bảng này.

```text
task_id | job | version | biến thay đổi | elapsed_s | wait_s | gateway_s | first_save_s | token F/S/P | 429 | timeout loại nào | stop | verifier | đúng/tổng | ghi thừa | mã lỗi | lượt sai đầu | bằng chứng đã lọc | kết luận
```

| Tín hiệu đầu tiên | Xử lý tiếp theo | Việc liên quan |
|---|---|---|
| Không có bước agent, Docker hoặc allowlist lỗi | Gắn HẠ TẦNG, kiểm môi trường, image probe Alpine và WSL theo hướng dẫn BTC. Không sửa cấu hình task. | T01 |
| Chưa gửi request đã hết hạn, 429 hoặc timeout mạng | Phân loại bằng mốc gửi và phản hồi, đối chiếu cửa sổ 60 giây. | T02–T04 |
| Đọc lặp, không có thao tác lưu | So ảnh trước/sau, tiêu điểm, phạm vi và thời gian còn lại. | T05–T07 |
| Đã gửi nhưng không có xác nhận | Ưu tiên đọc lại, kiểm định dạng và mã bản ghi. Cấm gửi lại mù. | T08–T10 |
| Tệp và ứng dụng khác nhau | Đối chiếu sổ thao tác đã xác nhận, thời điểm tạo báo cáo và dữ liệu sau ghi. | T05, T09 |
| Đủ dòng nhưng sai nội dung | Truy nguồn từng giá trị, ngày hiệu lực, chữ/số, quy tắc ưu tiên và công thức. | T11–T16 |

### 5.2. Thử A/B

- **A** là bản sau sửa lỗi xác định, chưa đổi chính sách model. **B** chỉ đổi một yếu tố, theo thứ tự lọc ngữ cảnh, suy luận Swift, suy luận Pro chọn lọc. Sau mỗi vòng chỉ lấy biến thể đã đạt làm nền tiếp theo.
- Dùng cặp S02, S06, S08, S10, S12 và C02. Giữ cùng đề, giới hạn, máy, cấu hình khác và môi trường mới. Đảo thứ tự A/B giữa các cặp, chạy tuần tự. Tránh đè cửa sổ quota giữa hai lần đo. Chạy thêm cặp đảo chiều khi kết quả bất nhất hoặc ảnh hưởng quyết định chọn bản.
- Ưu tiên số trường và quyết định đúng, rồi số bài còn thiếu, rồi thời gian và token. Chấp nhận B khi không làm sai ca A đã đúng, không có ghi thừa và tăng số ca đúng hoặc giảm ít nhất 10% tổng thời gian trên cùng tập khi chất lượng ngang nhau. Mức 10% là ngưỡng thực dụng của đội. Nếu không rõ thì giữ A.
- Không thay đồng thời stream, model, prompt, ngưỡng nén và verifier. Không dùng điểm so sánh giữa hai batch cũ để tuyên bố tác dụng của một thay đổi.

### 5.3. Điều kiện nội bộ trước khi chạy b0009

- [ ] **Kiểm thử mã** · Toàn bộ test hiện hữu và test mới đều qua, Ruff sạch. Mốc 370 test từ hồ sơ cũ cần chạy lại. Xác minh mã nguồn chính và bản trong kit giống nhau.
- [ ] **Sáu bài mẫu** · Cùng một bản ứng viên đạt 6/6 reward chính thức trong lần kiểm tra mới. Không ghép điểm từ bản cũ. Sáu bài mẫu không bảo đảm chất lượng Public.
- [ ] **12 ca S** · Đủ bằng chứng nội dung cho cả 12, không còn timeout, không có thao tác sai phạm vi hay trùng lặp. Mục tiêu tối ưu phụ là giảm ít nhất 20% thời gian chờ trên cùng tập, từ 57,9 xuống tối đa 46,3 phút. Không đổi độ chính xác lấy chỉ số chờ.
- [ ] **7 ca R và 3 ca C** · 11/11 ca mất ghi được giải trình theo tập đích, ba bài HTML có chứng cứ trước/sau, hai ca viết tay đúng và không có dòng hoàn trái quy định. Mọi ca THIẾU phải được xử lý trước khi công bố đạt.
- [ ] **Lịch chạy** · Dựa trên b0008, dành khoảng 10,82 giờ xử lý cộng dự phòng dựng môi trường, đóng gói và nộp. Dự trù ít nhất 14 giờ cho batch tuần tự, cập nhật theo số đo mới. Kiểm ngân sách ngày riêng từng model và thời hạn Portal. Nếu thiếu thời gian, ưu tiên giữ bản ổn định, không ghép các lần chạy.
- [ ] **Trước nộp** · Kiểm đủ 100 ID trong một batch, trajectory hợp lệ, kiểm bảng mục 7 bằng kết quả mới, ghi rõ mọi ca còn rủi ro. Chỉ Portal xác nhận tổng điểm.

<a id="run"></a>
## 6. Hướng dẫn thao tác khi đã sẵn sàng

Các lệnh PowerShell dưới đây chỉ để tham khảo sau khi triển khai và đồng bộ. Bắt đầu ở thư mục gốc workspace. Không tự nạp khóa trong lệnh, không in biến môi trường. Môi trường chạy hợp lệ do kit quản lý.

**Kiểm tra mã ứng viên**

```powershell
Push-Location .\vnpt-builder-harness
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider
.\.venv\Scripts\ruff.exe check src tests
Pop-Location
```

**Thử riêng một bài** · Đổi biến `$task` theo mục 7. Với bài mẫu, đổi `public` thành `examples` và chọn ID mẫu. Mỗi lần dùng tên job mới.

```powershell
Push-Location .\track2-kit\kit
$env:PYTHONUTF8 = '1'
$agent = 'vnpt_harness.harbor_agent:VNPTBuilderHarborAgent'
$task = 'd4.xem-bao-cao.s0100'
$job = 'smoke_' + $task + '_' + (Get-Date -Format 'yyyyMMdd_HHmmss')
.\.venv\Scripts\track2.exe run -p "tasks/public/$task" --agent-import-path $agent --jobs-dir jobs --job-name $job -n 1 -k 1
Pop-Location
```

Sáu ID mẫu cần kiểm tra gồm `d1.tra-cuu-doanh-so.s0001`, `d2.tra-nhieu-ma.s0004`, `d3.chuyen-du-lieu-cu.s0004`, `d4.tong-tien-hoa-don.s0008`, `d5.xep-lich-phong-van.s0001` và `d6.huy-doi-don.s0002`.

**Batch chính thức** · Chỉ chạy sau khi đạt mục 5, có quyết định chạy và mã b0009 chưa sử dụng. Các lệnh dưới đây thực hiện từ `track2-kit/kit`. Không chạy nối tiếp cả ba thao tác một cách tự động.

```powershell
.\.venv\Scripts\track2.exe batch run --batch-id b0009 --agent-import-path vnpt_harness.harbor_agent:VNPTBuilderHarborAgent -n 1
```

Nếu batch bị ngắt, chỉ tiếp tục theo cơ chế của CLI. Kit tự quyết định những lượt đủ điều kiện. Không chạy bù thủ công cho timeout hoặc lỗi Harness.

```powershell
.\.venv\Scripts\track2.exe batch resume b0009
```

Khi đủ 100 bài, kiểm tra có `trajectory.json` cập nhật sau mỗi bước với nội dung và ID phản hồi. Đóng gói bằng CLI, đọc cảnh báo và giữ nguyên ZIP.

```powershell
.\.venv\Scripts\track2.exe submit pack b0009
```

- **Public** · Một batch duy nhất, 100 ID, mỗi ID đúng một lượt theo CLI. ZIP tối đa 200 MB, tối đa 5 lần nộp mỗi ngày theo giờ Việt Nam. Không chèn thủ công báo cáo vào ZIP đã pack. Theo FAQ câu 11, Public kết thúc **23:59 ngày 30/12/2026**.
- **Hồ sơ sau Public** · FAQ câu 11 hướng dẫn nộp liên kết Google Drive và SHA-256 riêng của `code.zip` chứa báo cáo kỹ thuật PDF tối đa 5 trang và `image.tar.gz` qua Portal, từ **00:00 đến 23:59 ngày 31/12/2026 GMT+7**. Đối chiếu lại thông báo BTC trước khi nộp.
- **Private** · Kiểm Linux amd64, Python 3.12, Harbor 0.27.0, module ngay dưới WORKDIR, không VOLUME, image nén tối đa 2 GB. Thử UID 65534, root filesystem chỉ đọc, mạng tắt, thư mục tạm theo hướng dẫn, 2 CPU và 4 GB RAM. Kiểm import, hai engine OCR và không phụ thuộc tải gói lúc chạy. Không dùng kết quả image cũ để chứng nhận bản mới.

<a id="tasks"></a>
## 7. Phiếu kiểm tra đủ 100 nhiệm vụ

[D1](#d1) · [D2](#d2) · [D3](#d3) · [D4](#d4) · [D5](#d5) · [D6](#d6)

Mỗi dòng dẫn đến đề gốc của đúng biến thể và thể hiện **mốc cũ**, chưa phải kết quả bản mới. Dùng tiêu chí chung của nhóm kết hợp yêu cầu riêng trong đề. Chỉ đánh dấu khi có bằng chứng đạt. Đây là danh sách kiểm tra, không yêu cầu chạy riêng cả 100 bài trước batch.

- Dòng có mã S, R, C thuộc mục 4. Các dòng còn lại được kiểm khi thử hồi quy hoặc hậu kiểm batch. Ưu tiên timeout và xác minh dở trước bài đã hoàn tất trong cùng nhóm.
- Thời gian theo giây, lần lượt **tổng / chờ** của b0008, làm tròn. **Ghi** là số thao tác dữ liệu ngoài audit b0003 → b0008. Ký hiệu “—” là không có số liệu, khác với số 0. **Tệp** là số tệp đầu ra của b0008. Nhiều bài GUI chỉ yêu cầu lưu vào ứng dụng.
- Cờ **mất ghi** dùng để truy vết. Cờ **thiếu GET** dùng để kiểm lại chứng cứ. Không đưa các mốc lịch sử này vào prompt hoặc logic Harness.

<a id="d1"></a>
### D1 · 17 bài · 8 timeout ở b0008

#### 01 · d1.cap-nhat-gia-hang-loat

Kiểm nguồn giá, ghép đúng mã cửa hàng và nhà cung cấp, giá nhập/bán, lý do giữ giá và hai tập mã trong báo cáo. Đọc lại trước và sau thay đổi.

- [ ] [d1.cap-nhat-gia-hang-loat.s0100](../../track2-kit/kit/tasks/public/d1.cap-nhat-gia-hang-loat.s0100/instruction.md) · **S01 · thiếu GET** · Web · `timeout` · 567 / 428 s · Ghi 4 → 4 · Tệp 1
- [ ] [d1.cap-nhat-gia-hang-loat.s0101](../../track2-kit/kit/tasks/public/d1.cap-nhat-gia-hang-loat.s0101/instruction.md) · **S02** · Web · `completed` · 390 / 248 s · Ghi 14 → 14 · Tệp 1
- [ ] [d1.cap-nhat-gia-hang-loat.s0103](../../track2-kit/kit/tasks/public/d1.cap-nhat-gia-hang-loat.s0103/instruction.md) · **S03 · thiếu GET** · Web · `verification_incomplete` · 578 / 396 s · Ghi 4 → 4 · Tệp 1
- [ ] [d1.cap-nhat-gia-hang-loat.s0117](../../track2-kit/kit/tasks/public/d1.cap-nhat-gia-hang-loat.s0117/instruction.md) · **C01 · thiếu GET** · Web · `verification_incomplete` · 525 / 349 s · Ghi 10 → 10 · Tệp 1

#### 02 · d1.dieu-chinh-ton-kho

Đối chiếu biên bản với kho, khóa đúng mã, tính lượng và tiền có dấu. Kiểm phiếu, dòng bị loại, tồn cuối và lý do.

- [ ] [d1.dieu-chinh-ton-kho.s0100](../../track2-kit/kit/tasks/public/d1.dieu-chinh-ton-kho.s0100/instruction.md) · Web · `timeout` · 570 / 424 s · Ghi 9 → 13 · Tệp 1
- [ ] [d1.dieu-chinh-ton-kho.s0101](../../track2-kit/kit/tasks/public/d1.dieu-chinh-ton-kho.s0101/instruction.md) · **S04 · mất ghi** · Web · `timeout` · 564 / 361 s · Ghi 12 → 0 · Tệp 1
- [ ] [d1.dieu-chinh-ton-kho.s0103](../../track2-kit/kit/tasks/public/d1.dieu-chinh-ton-kho.s0103/instruction.md) · Web · `completed` · 521 / 368 s · Ghi 12 → 31 · Tệp 1
- [ ] [d1.dieu-chinh-ton-kho.s0105](../../track2-kit/kit/tasks/public/d1.dieu-chinh-ton-kho.s0105/instruction.md) · Web · `timeout` · 568 / 375 s · Ghi 9 → 9 · Tệp 1
- [ ] [d1.dieu-chinh-ton-kho.s0106](../../track2-kit/kit/tasks/public/d1.dieu-chinh-ton-kho.s0106/instruction.md) · Web · `completed` · 525 / 301 s · Ghi 12 → 12 · Tệp 1

#### 03 · d1.duyet-phieu-chi-gui

Lọc phòng và trạng thái chờ. Phóng vùng chữ ký, dấu và số tiền. Đối chiếu quyết định, mã từ chối và tổng.

- [ ] [d1.duyet-phieu-chi-gui.s0104](../../track2-kit/kit/tasks/public/d1.duyet-phieu-chi-gui.s0104/instruction.md) · GUI HTTP · `timeout` · 573 / 288 s · Ghi 2 → 2 · Tệp 1
- [ ] [d1.duyet-phieu-chi-gui.s0105](../../track2-kit/kit/tasks/public/d1.duyet-phieu-chi-gui.s0105/instruction.md) · GUI HTTP · `timeout` · 565 / 307 s · Ghi 0 → 2 · Tệp 1
- [ ] [d1.duyet-phieu-chi-gui.s0116](../../track2-kit/kit/tasks/public/d1.duyet-phieu-chi-gui.s0116/instruction.md) · **R01 · mất ghi** · GUI HTTP · `timeout` · 577 / 293 s · Ghi 2 → 0 · Tệp 1

#### 04 · d1.nhap-kho-theo-giao-hang

Ghép từng phiếu giao với chứng từ đặt hàng. Kiểm số thực nhận, chênh lệch, từ chối, phiếu đã nhập và tổng giá trị.

- [ ] [d1.nhap-kho-theo-giao-hang.s0105](../../track2-kit/kit/tasks/public/d1.nhap-kho-theo-giao-hang.s0105/instruction.md) · Web · `timeout` · 584 / 328 s · Ghi 26 → 54 · Tệp 1
- [ ] [d1.nhap-kho-theo-giao-hang.s0106](../../track2-kit/kit/tasks/public/d1.nhap-kho-theo-giao-hang.s0106/instruction.md) · Web · `completed` · 466 / 268 s · Ghi 33 → 33 · Tệp 1
- [ ] [d1.nhap-kho-theo-giao-hang.s0111](../../track2-kit/kit/tasks/public/d1.nhap-kho-theo-giao-hang.s0111/instruction.md) · Web · `verification_incomplete` · 507 / 382 s · Ghi 16 → 16 · Tệp 1
- [ ] [d1.nhap-kho-theo-giao-hang.s0112](../../track2-kit/kit/tasks/public/d1.nhap-kho-theo-giao-hang.s0112/instruction.md) · Web · `completed` · 528 / 328 s · Ghi 22 → 22 · Tệp 1
- [ ] [d1.nhap-kho-theo-giao-hang.s0125](../../track2-kit/kit/tasks/public/d1.nhap-kho-theo-giao-hang.s0125/instruction.md) · Web · `verification_incomplete` · 567 / 354 s · Ghi 20 → 20 · Tệp 1

<a id="d2"></a>
### D2 · 17 bài · 3 timeout ở b0008

#### 05 · d2.bang-cong-luong

Tách công thường và làm thêm theo ngày, kiểm mã nhân viên và quy tắc làm tròn. Tính lại từng cột tiền.

- [ ] [d2.bang-cong-luong.s0100](../../track2-kit/kit/tasks/public/d2.bang-cong-luong.s0100/instruction.md) · **S05** · Tệp · `completed` · 73 / 25 s · Ghi — → — · Tệp 1
- [ ] [d2.bang-cong-luong.s0101](../../track2-kit/kit/tasks/public/d2.bang-cong-luong.s0101/instruction.md) · Tệp · `completed` · 43 / 0 s · Ghi — → — · Tệp 1

#### 06 · d2.cong-theo-thang

Chuẩn hóa ngày và kỳ, phân loại khoản chi theo ngày chốt. So từng ô tổng hợp với dòng nguồn và giữ nguyên phần khác.

- [ ] [d2.cong-theo-thang.s0100](../../track2-kit/kit/tasks/public/d2.cong-theo-thang.s0100/instruction.md) · Tệp · `completed` · 345 / 214 s · Ghi — → — · Tệp 1
- [ ] [d2.cong-theo-thang.s0101](../../track2-kit/kit/tasks/public/d2.cong-theo-thang.s0101/instruction.md) · Tệp · `completed` · 234 / 124 s · Ghi — → — · Tệp 1

#### 07 · d2.dien-gia-tri

Xử lý lớp gộp, phân biệt điểm 0 với ô trống. Áp dụng các bước theo thứ tự, kiểm lại từng ô đích. Với s0101 chuẩn hóa mã, chọn phiếu áp dụng có ngày muộn nhất và giữ nguyên sheet phiếu.

- [ ] [d2.dien-gia-tri.s0100](../../track2-kit/kit/tasks/public/d2.dien-gia-tri.s0100/instruction.md) · Tệp · `completed` · 204 / 42 s · Ghi — → — · Tệp 1
- [ ] [d2.dien-gia-tri.s0101](../../track2-kit/kit/tasks/public/d2.dien-gia-tri.s0101/instruction.md) · Tệp · `completed` · 152 / 73 s · Ghi — → — · Tệp 1

#### 08 · d2.duyet-chi-quy

Kiểm tuần, số dư, hạn mức và chứng từ. Đối chiếu mã từ chối, tổng duyệt và số phiếu đã xử lý trên GUI.

- [ ] [d2.duyet-chi-quy.s0100](../../track2-kit/kit/tasks/public/d2.duyet-chi-quy.s0100/instruction.md) · **R02 · mất ghi** · X11 · `timeout` · 570 / 359 s · Ghi 4 → 0 · Tệp 1
- [ ] [d2.duyet-chi-quy.s0101](../../track2-kit/kit/tasks/public/d2.duyet-chi-quy.s0101/instruction.md) · X11 · `timeout` · 576 / 364 s · Ghi 5 → 5 · Tệp 1

#### 09 · d2.duyet-don-nghi-phep

Lọc phòng và kỳ đúng cả khi qua năm. Kiểm quỹ phép, ca trực, trạng thái nhân viên, ngày lễ và số đơn hai nhóm.

- [ ] [d2.duyet-don-nghi-phep.s0100](../../track2-kit/kit/tasks/public/d2.duyet-don-nghi-phep.s0100/instruction.md) · X11 · `completed` · 521 / 320 s · Ghi 3 → 3 · Tệp 1
- [ ] [d2.duyet-don-nghi-phep.s0106](../../track2-kit/kit/tasks/public/d2.duyet-don-nghi-phep.s0106/instruction.md) · **S06** · X11 · `timeout` · 566 / 346 s · Ghi 3 → 2 · Tệp 1

#### 10 · d2.duyet-thanh-toan-ncc

Áp quy chế đúng thứ tự lý do. Kiểm hóa đơn, nghiệm thu, công nợ, phạt, tạm ứng và tiền thực trả không âm.

- [ ] [d2.duyet-thanh-toan-ncc.s0100](../../track2-kit/kit/tasks/public/d2.duyet-thanh-toan-ncc.s0100/instruction.md) · Tệp · `verification_incomplete` · 284 / 158 s · Ghi — → — · Tệp 1
- [ ] [d2.duyet-thanh-toan-ncc.s0101](../../track2-kit/kit/tasks/public/d2.duyet-thanh-toan-ncc.s0101/instruction.md) · Tệp · `verification_incomplete` · 297 / 152 s · Ghi — → — · Tệp 2
- [ ] [d2.duyet-thanh-toan-ncc.s0102](../../track2-kit/kit/tasks/public/d2.duyet-thanh-toan-ncc.s0102/instruction.md) · Tệp · `verification_incomplete` · 105 / 14 s · Ghi — → — · Tệp 1

#### 11 · d2.max-theo-nhom

Chuẩn hóa mã chi nhánh, tháng và tiền, xét dòng loại/điều chỉnh và đồng hạng theo đề. Đối chiếu từng nhóm.

- [ ] [d2.max-theo-nhom.s0100](../../track2-kit/kit/tasks/public/d2.max-theo-nhom.s0100/instruction.md) · Tệp · `completed` · 155 / 70 s · Ghi — → — · Tệp 1
- [ ] [d2.max-theo-nhom.s0101](../../track2-kit/kit/tasks/public/d2.max-theo-nhom.s0101/instruction.md) · Tệp · `verification_incomplete` · 536 / 334 s · Ghi — → — · Tệp 1

#### 12 · d2.tach-thanh-dong

Tách đơn theo đúng ngữ nghĩa, giữ mã, thứ tự và kiểu số. Kiểm dòng hủy, ghi chú, số dòng và vùng kết quả.

- [ ] [d2.tach-thanh-dong.s0100](../../track2-kit/kit/tasks/public/d2.tach-thanh-dong.s0100/instruction.md) · Tệp · `completed` · 104 / 38 s · Ghi — → — · Tệp 1
- [ ] [d2.tach-thanh-dong.s0101](../../track2-kit/kit/tasks/public/d2.tach-thanh-dong.s0101/instruction.md) · Tệp · `completed` · 224 / 123 s · Ghi — → — · Tệp 1

<a id="d3"></a>
### D3 · 17 bài · 7 timeout ở b0008

#### 13 · d3.don-thu-muc-chung

Lập danh mục trước xử lý. Áp quy chế trùng tên, phiên bản và ngoại lệ. So cây thư mục cùng báo cáo, không mất tệp phải giữ.

- [ ] [d3.don-thu-muc-chung.s0100](../../track2-kit/kit/tasks/public/d3.don-thu-muc-chung.s0100/instruction.md) · Tệp · `timeout` · 559 / 241 s · Ghi — → — · Tệp 16
- [ ] [d3.don-thu-muc-chung.s0102](../../track2-kit/kit/tasks/public/d3.don-thu-muc-chung.s0102/instruction.md) · Tệp · `timeout` · 573 / 282 s · Ghi — → — · Tệp 13
- [ ] [d3.don-thu-muc-chung.s0103](../../track2-kit/kit/tasks/public/d3.don-thu-muc-chung.s0103/instruction.md) · Tệp · `completed` · 29 / 0 s · Ghi — → — · Tệp 4
- [ ] [d3.don-thu-muc-chung.s0114](../../track2-kit/kit/tasks/public/d3.don-thu-muc-chung.s0114/instruction.md) · Tệp · `completed` · 74 / 32 s · Ghi — → — · Tệp 4

#### 14 · d3.khoi-phuc-sao-luu

Xác minh chuỗi bản sao, checksum, dấu xóa và quyền. Đối chiếu nội dung, đường dẫn, phân quyền và báo cáo sau giải nén.

- [ ] [d3.khoi-phuc-sao-luu.s0100](../../track2-kit/kit/tasks/public/d3.khoi-phuc-sao-luu.s0100/instruction.md) · **S07** · Tệp · `timeout` · 584 / 281 s · Ghi — → — · Tệp 19
- [ ] [d3.khoi-phuc-sao-luu.s0101](../../track2-kit/kit/tasks/public/d3.khoi-phuc-sao-luu.s0101/instruction.md) · Tệp · `completed` · 134 / 46 s · Ghi — → — · Tệp 5
- [ ] [d3.khoi-phuc-sao-luu.s0105](../../track2-kit/kit/tasks/public/d3.khoi-phuc-sao-luu.s0105/instruction.md) · Tệp · `timeout` · 556 / 290 s · Ghi — → — · Tệp 19

#### 15 · d3.phan-tich-nhat-ky

Đọc đủ log xoay vòng và nén, chuẩn hóa múi giờ, kiểm trùng và cửa sổ thời gian. Truy ngược từng số liệu về sự kiện nguồn.

- [ ] [d3.phan-tich-nhat-ky.s0100](../../track2-kit/kit/tasks/public/d3.phan-tich-nhat-ky.s0100/instruction.md) · Tệp · `timeout` · 561 / 332 s · Ghi — → — · Tệp 1
- [ ] [d3.phan-tich-nhat-ky.s0102](../../track2-kit/kit/tasks/public/d3.phan-tich-nhat-ky.s0102/instruction.md) · Tệp · `completed` · 266 / 129 s · Ghi — → — · Tệp 1
- [ ] [d3.phan-tich-nhat-ky.s0106](../../track2-kit/kit/tasks/public/d3.phan-tich-nhat-ky.s0106/instruction.md) · Tệp · `completed` · 91 / 53 s · Ghi — → — · Tệp 1
- [ ] [d3.phan-tich-nhat-ky.s0110](../../track2-kit/kit/tasks/public/d3.phan-tich-nhat-ky.s0110/instruction.md) · Tệp · `completed` · 35 / 0 s · Ghi — → — · Tệp 1

#### 16 · d3.ra-soat-du-lieu-ca-nhan

Duyệt đủ thư mục và định dạng. Kiểm ngoại lệ theo quy định và phạm vi xử lý. Không sao chép thông tin cá nhân vào log kiểm thử.

- [ ] [d3.ra-soat-du-lieu-ca-nhan.s0100](../../track2-kit/kit/tasks/public/d3.ra-soat-du-lieu-ca-nhan.s0100/instruction.md) · Tệp · `verification_incomplete` · 558 / 136 s · Ghi — → — · Tệp 22
- [ ] [d3.ra-soat-du-lieu-ca-nhan.s0105](../../track2-kit/kit/tasks/public/d3.ra-soat-du-lieu-ca-nhan.s0105/instruction.md) · Tệp · `verification_incomplete` · 407 / 212 s · Ghi — → — · Tệp 7
- [ ] [d3.ra-soat-du-lieu-ca-nhan.s0106](../../track2-kit/kit/tasks/public/d3.ra-soat-du-lieu-ca-nhan.s0106/instruction.md) · Tệp · `timeout` · 573 / 296 s · Ghi — → — · Tệp 20

#### 17 · d3.sua-cau-hinh

Đối chiếu thứ tự hiệu lực chính sách. Kiểm cú pháp, khóa được phép đổi, tham chiếu chéo và tệp báo cáo. Không đưa giá trị bí mật vào log.

- [ ] [d3.sua-cau-hinh.s0100](../../track2-kit/kit/tasks/public/d3.sua-cau-hinh.s0100/instruction.md) · Tệp · `completed` · 93 / 45 s · Ghi — → — · Tệp 8
- [ ] [d3.sua-cau-hinh.s0101](../../track2-kit/kit/tasks/public/d3.sua-cau-hinh.s0101/instruction.md) · Tệp · `timeout` · 556 / 193 s · Ghi — → — · Tệp 15
- [ ] [d3.sua-cau-hinh.s0102](../../track2-kit/kit/tasks/public/d3.sua-cau-hinh.s0102/instruction.md) · Tệp · `completed` · 263 / 118 s · Ghi — → — · Tệp 8

<a id="d4"></a>
### D4 · 16 bài · 1 timeout ở b0008

#### 18 · d4.doi-chieu-nhap-kho

Ghép dòng hóa đơn với biên bản kiểm nhận. Tính thiếu, tiền theo lượng đạt và thuế đúng cách làm tròn. Lưu và kiểm form.

- [ ] [d4.doi-chieu-nhap-kho.s0100](../../track2-kit/kit/tasks/public/d4.doi-chieu-nhap-kho.s0100/instruction.md) · X11 · `completed` · 163 / 87 s · Ghi 3 → 3 · Tệp 0
- [ ] [d4.doi-chieu-nhap-kho.s0102](../../track2-kit/kit/tasks/public/d4.doi-chieu-nhap-kho.s0102/instruction.md) · X11 · `completed` · 207 / 132 s · Ghi 3 → 3 · Tệp 0

#### 19 · d4.hoa-don-viet-tay

Khử trùng số phiếu, giữ số 0 đầu, đọc đủ 5 trường. Ưu tiên số tiền viết bằng chữ khi đề quy định, kiểm CSV UTF-8.

- [ ] [d4.hoa-don-viet-tay.s0100](../../track2-kit/kit/tasks/public/d4.hoa-don-viet-tay.s0100/instruction.md) · **S09** · Tệp · `completed` · 72 / 25 s · Ghi — → — · Tệp 1
- [ ] [d4.hoa-don-viet-tay.s0102](../../track2-kit/kit/tasks/public/d4.hoa-don-viet-tay.s0102/instruction.md) · Tệp · `completed` · 72 / 26 s · Ghi — → — · Tệp 1
- [ ] [d4.hoa-don-viet-tay.s0104](../../track2-kit/kit/tasks/public/d4.hoa-don-viet-tay.s0104/instruction.md) · **C02** · Tệp · `completed` · 72 / 32 s · Ghi — → — · Tệp 1

#### 20 · d4.tim-hoa-don

Chọn đúng hóa đơn, kiểm tổng cả ba, giữ giá trị quy định cho ô mờ. CSV chỉ một dòng dữ liệu.

- [ ] [d4.tim-hoa-don.s0100](../../track2-kit/kit/tasks/public/d4.tim-hoa-don.s0100/instruction.md) · Tệp · `completed` · 202 / 94 s · Ghi — → — · Tệp 1

#### 21 · d4.tong-theo-cua-hang

Phân loại hóa đơn theo cửa hàng, kiểm số hóa đơn và tổng từng nơi, đối chiếu tổng toàn bộ và cấu trúc XLSX.

- [ ] [d4.tong-theo-cua-hang.s0104](../../track2-kit/kit/tasks/public/d4.tong-theo-cua-hang.s0104/instruction.md) · Tệp · `completed` · 478 / 209 s · Ghi — → — · Tệp 1

#### 22 · d4.tra-danh-sach

Lấy số của chính công văn và người ký. s0100 lấy thêm nơi nhận chính sau “Kính gửi”, s0101 lấy chức danh người ký. Kiểm đúng ba dòng key=value và bỏ dấu câu cuối giá trị theo đề.

- [ ] [d4.tra-danh-sach.s0102](../../track2-kit/kit/tasks/public/d4.tra-danh-sach.s0102/instruction.md) · Tệp · `completed` · 262 / 171 s · Ghi — → — · Tệp 1

#### 23 · d4.trich-cong-van

Đọc đủ trang, phân biệt ngày, số văn bản và đơn vị. So từng khóa, dấu tiếng Việt và định dạng key=value.

- [ ] [d4.trich-cong-van.s0100](../../track2-kit/kit/tasks/public/d4.trich-cong-van.s0100/instruction.md) · Tệp · `completed` · 28 / 0 s · Ghi — → — · Tệp 1
- [ ] [d4.trich-cong-van.s0101](../../track2-kit/kit/tasks/public/d4.trich-cong-van.s0101/instruction.md) · Tệp · `completed` · 85 / 2 s · Ghi — → — · Tệp 1

#### 24 · d4.xem-bao-cao

Đọc đủ trang và xác nhận lưu form. s0100 lấy lương chính thức, phụ cấp trách nhiệm và tổng thu nhập tháng. s0101 lấy lương thử việc ban đầu, tính tổng 12 tháng không gia hạn thử việc và không cộng phụ cấp.

- [ ] [d4.xem-bao-cao.s0100](../../track2-kit/kit/tasks/public/d4.xem-bao-cao.s0100/instruction.md) · **S08 · mất ghi** · X11 · `timeout` · 567 / 346 s · Ghi 3 → 0 · Tệp 0
- [ ] [d4.xem-bao-cao.s0101](../../track2-kit/kit/tasks/public/d4.xem-bao-cao.s0101/instruction.md) · X11 · `completed` · 258 / 177 s · Ghi 3 → 3 · Tệp 0

#### 25 · d4.xem-hop-dong

Đọc đủ trang, phân biệt lương thử việc và chính thức. Đối chiếu phụ cấp, tổng thu nhập và xác nhận lưu form.

- [ ] [d4.xem-hop-dong.s0100](../../track2-kit/kit/tasks/public/d4.xem-hop-dong.s0100/instruction.md) · X11 · `completed` · 520 / 333 s · Ghi 3 → 3 · Tệp 0
- [ ] [d4.xem-hop-dong.s0101](../../track2-kit/kit/tasks/public/d4.xem-hop-dong.s0101/instruction.md) · X11 · `completed` · 336 / 189 s · Ghi 2 → 2 · Tệp 0

#### 26 · d4.xem-tim-hoa-don

Duyệt chứng từ qua màn hình, chọn đúng hóa đơn, đọc các trường, kiểm thông báo lưu. Không tính tệp rời thay cho lưu trong app.

- [ ] [d4.xem-tim-hoa-don.s0100](../../track2-kit/kit/tasks/public/d4.xem-tim-hoa-don.s0100/instruction.md) · X11 · `completed` · 219 / 121 s · Ghi — → — · Tệp 0
- [ ] [d4.xem-tim-hoa-don.s0103](../../track2-kit/kit/tasks/public/d4.xem-tim-hoa-don.s0103/instruction.md) · X11 · `completed` · 150 / 58 s · Ghi — → — · Tệp 0

<a id="d5"></a>
### D5 · 16 bài · 11 timeout ở b0008

#### 27 · d5.cap-nhat-thong-tin-khach

Đối chiếu MST, dấu, địa chỉ và thư yêu cầu. Chỉ cập nhật hồ sơ đủ điều kiện. Kiểm thư gửi và báo cáo từng khách.

- [ ] [d5.cap-nhat-thong-tin-khach.s0100](../../track2-kit/kit/tasks/public/d5.cap-nhat-thong-tin-khach.s0100/instruction.md) · GUI HTTP · `timeout` · 582 / 304 s · Ghi 4 → 3 · Tệp 1
- [ ] [d5.cap-nhat-thong-tin-khach.s0102](../../track2-kit/kit/tasks/public/d5.cap-nhat-thong-tin-khach.s0102/instruction.md) · **R03 · mất ghi** · GUI HTTP · `timeout` · 574 / 327 s · Ghi 4 → 0 · Tệp 1

#### 28 · d5.chon-nha-cung-cap

Gắn báo giá với nhà cung cấp và điều kiện loại. So tổng sau quy đổi theo đề, chọn đúng đề xuất, kiểm thư trả lời và báo cáo.

- [ ] [d5.chon-nha-cung-cap.s0101](../../track2-kit/kit/tasks/public/d5.chon-nha-cung-cap.s0101/instruction.md) · **R04 · mất ghi** · GUI HTTP · `timeout` · 581 / 361 s · Ghi 1 → 0 · Tệp 1
- [ ] [d5.chon-nha-cung-cap.s0103](../../track2-kit/kit/tasks/public/d5.chon-nha-cung-cap.s0103/instruction.md) · **R06 · mất ghi** · GUI HTTP · `verification_incomplete` · 568 / 331 s · Ghi 1 → 0 · Tệp 1

#### 29 · d5.doi-chieu-ba-ben

Ghép phiếu, hóa đơn XML và bút toán tới ngày chốt. Kiểm số còn lại, lý do, số hóa đơn có số 0 đầu, thao tác và thư.

- [ ] [d5.doi-chieu-ba-ben.s0100](../../track2-kit/kit/tasks/public/d5.doi-chieu-ba-ben.s0100/instruction.md) · Web · `verification_incomplete` · 553 / 349 s · Ghi 4 → 4 · Tệp 1
- [ ] [d5.doi-chieu-ba-ben.s0101](../../track2-kit/kit/tasks/public/d5.doi-chieu-ba-ben.s0101/instruction.md) · Web · `timeout` · 580 / 328 s · Ghi 13 → 14 · Tệp 1
- [ ] [d5.doi-chieu-ba-ben.s0102](../../track2-kit/kit/tasks/public/d5.doi-chieu-ba-ben.s0102/instruction.md) · Web · `completed` · 433 / 310 s · Ghi 4 → 4 · Tệp 1

#### 30 · d5.don-hang-b2b

Phân biệt đơn với thư hỏi. Xác định nhóm giá hiệu lực, đơn giá khách ghi, phụ lục và phần còn giao. Kiểm dòng đơn, thư và hai tập mã.

- [ ] [d5.don-hang-b2b.s0100](../../track2-kit/kit/tasks/public/d5.don-hang-b2b.s0100/instruction.md) · Web · `timeout` · 560 / 408 s · Ghi 6 → 11 · Tệp 1
- [ ] [d5.don-hang-b2b.s0101](../../track2-kit/kit/tasks/public/d5.don-hang-b2b.s0101/instruction.md) · **S10** · Web · `timeout` · 573 / 333 s · Ghi 0 → 15 · Tệp 1
- [ ] [d5.don-hang-b2b.s0104](../../track2-kit/kit/tasks/public/d5.don-hang-b2b.s0104/instruction.md) · Web · `completed` · 66 / 44 s · Ghi 5 → 4 · Tệp 1

#### 31 · d5.ho-so-du-thau

Đối chiếu loại hồ sơ, hiệu lực, bản trùng và bản thiếu. Kiểm đúng thư gốc, nhãn bắt buộc và các danh sách trong JSON.

- [ ] [d5.ho-so-du-thau.s0100](../../track2-kit/kit/tasks/public/d5.ho-so-du-thau.s0100/instruction.md) · Web · `timeout` · 569 / 332 s · Ghi 1 → 1 · Tệp 6
- [ ] [d5.ho-so-du-thau.s0101](../../track2-kit/kit/tasks/public/d5.ho-so-du-thau.s0101/instruction.md) · Web · `timeout` · 545 / 148 s · Ghi 0 → 0 · Tệp 5
- [ ] [d5.ho-so-du-thau.s0104](../../track2-kit/kit/tasks/public/d5.ho-so-du-thau.s0104/instruction.md) · Web · `timeout` · 550 / 336 s · Ghi 1 → 1 · Tệp 4

#### 32 · d5.tra-cuu-bao-hanh

Lọc yêu cầu mở, đọc đúng serial đánh dấu, tính hạn. Kiểm điều kiện đóng ticket, một thư cho mỗi yêu cầu và báo cáo.

- [ ] [d5.tra-cuu-bao-hanh.s0101](../../track2-kit/kit/tasks/public/d5.tra-cuu-bao-hanh.s0101/instruction.md) · **S11 · mất ghi** · Web · `timeout` · 565 / 320 s · Ghi 50 → 0 · Tệp 1
- [ ] [d5.tra-cuu-bao-hanh.s0102](../../track2-kit/kit/tasks/public/d5.tra-cuu-bao-hanh.s0102/instruction.md) · Web · `timeout` · 565 / 443 s · Ghi 2 → 4 · Tệp 1
- [ ] [d5.tra-cuu-bao-hanh.s0103](../../track2-kit/kit/tasks/public/d5.tra-cuu-bao-hanh.s0103/instruction.md) · Web · `completed` · 79 / 25 s · Ghi 4 → 4 · Tệp 1

<a id="d6"></a>
### D6 · 17 bài · 8 timeout ở b0008

#### 33 · d6.ap-dung-ma-giam-gia

Chỉ xét mã yêu cầu được giao. Kiểm điều kiện, giới hạn giảm và số tiền thực áp. Yêu cầu từ chối không làm thay đổi đơn.

- [ ] [d6.ap-dung-ma-giam-gia.s0103](../../track2-kit/kit/tasks/public/d6.ap-dung-ma-giam-gia.s0103/instruction.md) · Web · `timeout` · 576 / 393 s · Ghi 8 → 7 · Tệp 1
- [ ] [d6.ap-dung-ma-giam-gia.s0104](../../track2-kit/kit/tasks/public/d6.ap-dung-ma-giam-gia.s0104/instruction.md) · Web · `timeout` · 564 / 355 s · Ghi 3 → 4 · Tệp 1
- [ ] [d6.ap-dung-ma-giam-gia.s0105](../../track2-kit/kit/tasks/public/d6.ap-dung-ma-giam-gia.s0105/instruction.md) · Web · `timeout` · 574 / 378 s · Ghi 3 → 1 · Tệp 1
- [ ] [d6.ap-dung-ma-giam-gia.s0107](../../track2-kit/kit/tasks/public/d6.ap-dung-ma-giam-gia.s0107/instruction.md) · Web · `completed` · 131 / 79 s · Ghi 5 → 5 · Tệp 1

#### 34 · d6.cong-tac-phi

Lọc phòng và trạng thái. Kiểm chứng từ, ngày, định mức và khoản loại. So tổng phê duyệt và lý do từng đề nghị.

- [ ] [d6.cong-tac-phi.s0100](../../track2-kit/kit/tasks/public/d6.cong-tac-phi.s0100/instruction.md) · Web · `verification_incomplete` · 528 / 340 s · Ghi 3 → 5 · Tệp 1
- [ ] [d6.cong-tac-phi.s0101](../../track2-kit/kit/tasks/public/d6.cong-tac-phi.s0101/instruction.md) · Web · `completed` · 208 / 122 s · Ghi 3 → 3 · Tệp 1
- [ ] [d6.cong-tac-phi.s0102](../../track2-kit/kit/tasks/public/d6.cong-tac-phi.s0102/instruction.md) · Web · `timeout` · 577 / 386 s · Ghi 4 → 4 · Tệp 1
- [ ] [d6.cong-tac-phi.s0103](../../track2-kit/kit/tasks/public/d6.cong-tac-phi.s0103/instruction.md) · Web · `verification_incomplete` · 571 / 395 s · Ghi 4 → 4 · Tệp 1

#### 35 · d6.duyet-nghi-phep

Chốt đơn chờ đúng phòng, đối chiếu hồ sơ, quỹ, lịch và chứng từ. Kiểm kết quả GUI và báo cáo theo mã đơn.

- [ ] [d6.duyet-nghi-phep.s0100](../../track2-kit/kit/tasks/public/d6.duyet-nghi-phep.s0100/instruction.md) · GUI HTTP · `timeout` · 570 / 368 s · Ghi 0 → 0 · Tệp 1
- [ ] [d6.duyet-nghi-phep.s0102](../../track2-kit/kit/tasks/public/d6.duyet-nghi-phep.s0102/instruction.md) · **R07 · mất ghi** · GUI HTTP · `timeout` · 576 / 371 s · Ghi 3 → 0 · Tệp 1

#### 36 · d6.han-muc-cong-no

Chỉ mở chi tiết cho đơn chờ, xác định công nợ sau các khoản thu, áp hạn mức theo thứ tự. Kiểm kết quả và ngoại lệ từng đơn.

- [ ] [d6.han-muc-cong-no.s0100](../../track2-kit/kit/tasks/public/d6.han-muc-cong-no.s0100/instruction.md) · **R05 · mất ghi** · GUI HTTP · `timeout` · 576 / 371 s · Ghi 3 → 0 · Tệp 1
- [ ] [d6.han-muc-cong-no.s0113](../../track2-kit/kit/tasks/public/d6.han-muc-cong-no.s0113/instruction.md) · **S12 · mất ghi** · GUI HTTP · `timeout` · 577 / 363 s · Ghi 2 → 0 · Tệp 0

#### 37 · d6.hoan-tien

Tính từng dòng đủ điều kiện và phần bị từ chối. So phiếu hoàn, tổng tiền, trạng thái toàn phần/một phần/từ chối và lý do.

- [ ] [d6.hoan-tien.s0100](../../track2-kit/kit/tasks/public/d6.hoan-tien.s0100/instruction.md) · Web · `completed` · 69 / 44 s · Ghi 0 → 0 · Tệp 1
- [ ] [d6.hoan-tien.s0101](../../track2-kit/kit/tasks/public/d6.hoan-tien.s0101/instruction.md) · Web · `completed` · 146 / 64 s · Ghi 2 → 2 · Tệp 1
- [ ] [d6.hoan-tien.s0105](../../track2-kit/kit/tasks/public/d6.hoan-tien.s0105/instruction.md) · **C03** · Web · `verification_incomplete` · 498 / 371 s · Ghi 1 → 5 · Tệp 1
- [ ] [d6.hoan-tien.s0106](../../track2-kit/kit/tasks/public/d6.hoan-tien.s0106/instruction.md) · Web · `verification_incomplete` · 380 / 252 s · Ghi 1 → 1 · Tệp 1
- [ ] [d6.hoan-tien.s0115](../../track2-kit/kit/tasks/public/d6.hoan-tien.s0115/instruction.md) · Web · `completed` · 132 / 93 s · Ghi 0 → 0 · Tệp 1


<a id="sources"></a>
## 8. Nguồn và cách kiểm chứng

- [Bảng hậu kiểm bốn batch](../reports/b0008-vs-b0003-audit-100.csv) cung cấp số liệu từng ID. Đếm theo `b0008_stop` và `group` kết hợp `gui_mode`. Cộng `b8_wait_s` rồi chia tổng `b0008_elapsed_s` để tính tỷ lệ chờ. Đếm cờ `b3_writes_missing_b8` và `b8_missing_GET` độc lập. CSV không chứa đáp án chính thức.
- [Phân tích b0007](../reports/b0007-first-four-audit.md), [thử A/B trước đây](../reports/v0154-ab-private-audit.md) và [kiểm toán API](../reports/btc-api-harness-audit.md) là căn cứ để chọn phép thử. Dùng FAQ mới để cập nhật các giả định quota cũ.
- [FAQ bản có dấu gạch](../../BTC_DOC/v2/%5BFAQ%20-%20TRACK%202%5D%20VNPT_AI_Hackathon_2026.html) và [FAQ bản còn lại](../../BTC_DOC/v2/%5BFAQ%20Track%202%5D%20VNPT_AI_Hackathon_2026.html), các câu 11–15 và 24.
- [Hướng dẫn API v1.2](../../BTC_DOC/v2/VNPT-AI-Hackathon-2026_LLM-API-Integration_v1.2.pdf), mục 3.8, trang 10. [Hướng dẫn nộp Vòng 2](../../BTC_DOC/v2/Tài_liệu_mô_tả_phương_thức_nộp_bài_Track_2_The_Builder_Vòng_2.pdf), đặc biệt mục 6.3 trang 6 và yêu cầu đóng gói.
- [Kit Public](../../BTC_DOC/v2/vnptai-track2-kit-public-100.zip) và [README của CLI](../../track2-kit/kit/README.md). Đã đối chiếu nội dung 100 tệp đề công khai trong ZIP và kit đang cài sau khi chuẩn hóa xuống dòng. Phạm vi đối chiếu này không chứng nhận mọi tệp môi trường của kit.
