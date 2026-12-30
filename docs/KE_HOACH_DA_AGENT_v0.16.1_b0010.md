# Kế hoạch giao việc đa agent cho The Builder · v0.16.1 / b0010

**Phạm vi** · Tài liệu giao việc sau b0009. Tên phiên bản và batch là dự kiến. Chưa giao việc, sửa mã, chạy thử trực tuyến hay nộp bài. Mục tiêu dài hạn là 100 điểm. Mốc Portal cần vượt là **89,5**. Đội chỉ biết điểm tổng, vì vậy không quy đổi số ca sửa được thành điểm dự báo.

**Ưu tiên đầu tiên** · Ngăn ghi sai phạm vi, gửi trùng và báo hoàn tất khi chưa có bằng chứng. Giữ lại các năng lực đã chứng minh hiệu quả. Chỉ đổi cách chọn model sau khi đo trên cùng bộ ca.

[Khởi động](#start) · [Chứng cứ](#baseline) · [Hợp đồng chung](#contract) · [Phiếu giao việc](#tickets) · [Phối hợp](#coord) · [Bộ 24 ca](#cases) · [A/B và chi phí](#ab) · [Nghiệm thu](#gates) · [Mẫu bàn giao](#handoff)

<a id="start"></a>
## 1. Cách giao trong 5 phút

1. Giao **A0** cho một người hoặc một agent tích hợp duy nhất. Gửi cùng tệp này cho tất cả agent. Thư mục làm việc là `C:\project\VNPT_AI`. Mọi đường dẫn mã rút gọn dưới đây tính từ `vnpt-builder-harness/src/vnpt_harness/`. Đường dẫn `tests/`, `reports/`, `scripts/` tính từ `vnpt-builder-harness/`.
2. A0 chốt danh sách tệp, bản đối chứng và giao diện mục 3. A1 và A7 có thể bắt đầu kiểm tra ngoại tuyến ngay. A2–A6 chờ giao diện được chốt trước khi ghép mã.
3. Mỗi agent nhận **đoạn lệnh chung + đúng một phiếu A0–A7** bên dưới. Mỗi người chỉ sửa phạm vi của mình. Gửi đề xuất thay đổi tệp chung cho chủ sở hữu, không sửa hộ.
4. Chỉ A0 điều phối ghép bản, đồng bộ kit và chạy có quota khi đội giao quyền. A7 kiểm tra độc lập bằng dữ liệu đã lọc. Không agent nào tự khởi chạy batch hoặc gửi bài lên Portal theo tài liệu này.
5. Nếu chỉ có ba người, chia người 1 phụ trách A0 → A3, người 2 phụ trách A1 → A2 → A4, người 3 phụ trách A7 → A5 → A6. Giữ vai trò kiểm tra chéo, người viết không tự duyệt thay đổi của mình.

**Lệnh chung có thể sao chép**

```text
Bạn phụ trách <A#> của kế hoạch KE_HOACH_DA_AGENT_v0.16.1_b0010.md.
Đọc AGENTS.md, mục 2–3, phiếu của bạn, mục 5–9 và báo cáo b0009-forensic.md.
Trước khi sửa, gửi danh sách tệp, phụ thuộc, giả thuyết và ca thử có thể bác bỏ giả thuyết.
Viết ca tái hiện lỗi trước, rồi sửa và kiểm tra cả trường hợp đúng lẫn sai.
Chỉ sửa tệp được giao. Không thay test cũ để che lỗi, không ghi đè thay đổi của người khác.
Không truy cập tệp bí mật, không xem bộ chấm, không sửa task/job/ZIP, không gọi API thật,
không sửa kit, không cài sẵn lời giải theo ID. Dữ liệu test tự tạo, không sao chép hồ sơ thật.
Nếu cần tệp do người khác quản lý, mô tả thay đổi giao diện và chuyển cho A0.
Không tự mở rộng phạm vi hoặc tuyên bố đạt nếu thiếu bằng chứng.
Trả kết quả theo mục 9, kèm lệnh đã chạy, kết quả trước/sau và cách hoàn tác.
```

<a id="baseline"></a>
## 2. Chứng cứ và giới hạn cần giữ

Đọc [hậu kiểm b0009](../reports/b0009-forensic.md), [CSV 100 ID chuẩn hóa](../reports/b0009-forensic.csv), [bảng b0003–b0008](../reports/b0008-vs-b0003-audit-100.csv) và [37 nhóm đề cùng checklist 100 bài](KE_HOACH_v0.16.0_b0009.md#tasks). Mã K01–K24 bên dưới là bộ mới, không tái sử dụng nhãn S/R/C cũ.

| Mốc | Điều đã biết | Cách dùng |
|---|---|---|
| b0003 · 89,5 | 96 completed, 0 timeout, 4 hết lượt. Có bài làm sai dù điểm tổng cao. | Đối chiếu hành vi và chi phí. Không coi mọi đầu ra là đáp án chuẩn. |
| b0008 · 63,9 | 38 timeout. Có 11 bài chuyển từ có thao tác ghi ở b0003 sang 0 thao tác. | Phòng tái phát. b0009 có ghi trở lại ở 10/11, điều đó chưa chứng minh ghi đúng. |
| b0009 · 74,1 | 37 completed, 42 verification_incomplete, 21 timeout. Chờ 318,1/554,2 phút. | Đối chứng kỹ thuật gần nhất. Tách trạng thái dừng, kết quả nội bộ và độ đúng của dữ liệu. |
| Mã hiện tại | Phiên bản 0.16.0. 59 tệp Python nguồn và kit khớp khi lập kế hoạch. | A0 chụp lại mã trước thay đổi. Số tệp được phép tăng khi thêm module. |

**Không đặt toàn bộ kế hoạch phụ thuộc khôi phục b0003.** Chưa tìm thấy bản mã gốc đã xác thực trong các vị trí dự án đã kiểm. Danh sách thành viên ZIP b0003 không có tệp Python và 45 gói nén nằm trong vùng sao lưu dữ liệu task. Không lấy dữ liệu bài thi dựng thành mã. Nếu tìm thấy snapshot khác, kiểm phiên bản, hash và xuất xứ, giữ riêng. Nếu thiếu, mọi bản cấu hình mô phỏng chỉ ghi là “gần b0003”. Không có lịch sử Git được xác nhận ở gốc workspace và thư mục Harness.

**Ràng buộc cho mọi agent**

- Không mở, đọc, in, sao chép hoặc lưu tệp khóa, thông tin xác thực, cookie hay giá trị môi trường nhạy cảm. Không quét đệ quy toàn workspace để tạo snapshot. Không xuất prompt, mã do model sinh, header mạng hoặc nội dung thư thật vào báo cáo mới.
- Chỉ đọc các trường hậu kiểm cần thiết trong kết quả đội được phép xem. Chỉ đọc dữ liệu ứng dụng khi chạy bằng đường được đề và BTC cho phép. Không dùng tệp hậu kiểm của runner, SQL, bộ chấm hay báo cáo lịch sử làm nguồn quyết định cho Harness. Không sửa `tasks/`, job cũ hay ZIP đã pack.
- Ở GUI, X11 chỉ thao tác `xdotool` và chụp `import`. HTTP GUI chỉ dùng status, screenshot và action theo BTC. Đọc nội dung phần mềm qua ảnh. Không dùng DOM hoặc đường web nghiệp vụ thay cho GUI.
- `setup()` có 360 giây riêng chỉ để nạp công cụ tĩnh. `run()` tối đa 600 giây kể cả chờ và retry. Ghi trajectory theo kit. Cấm dịch vụ OCR ngoài, model ngoài và lời giải cài theo task. Giữ Tesseract 5 LSTM và RapidOCR nguyên bản offline theo FAQ.
- Public dùng chung mọi task của đội, 20 RPM, 200K TPM tổng, Flash/Swift/Pro 80K/66,7K/53,3K TPM. Ngày 60M/50M/40M. Giữ biên bảo thủ hiện hành, chạy thử tuần tự. Private theo hướng dẫn và FAQ câu 14, giữ 30 RPM, 290K tổng bảo thủ, 114K/95K/76K, tối đa 5 đồng thời mỗi task. Không chỉnh quota để làm đẹp số đo.
- Giữ ngưỡng nén 35,2K, không cắt sớm output 1.200 ký tự, không đồng thời đổi stream, số vòng Critic và router. Không gỡ `LocalQuotaDeadlineError`. Bảo toàn Excel, OCR, B2B, đọc giá HTML và tách hai chế độ GUI của bản hiện tại.

<a id="contract"></a>
## 3. Giao diện chốt trước khi chia nhánh

Tên dưới đây là **đề xuất cho mã mới**. A0 thống nhất với A1 và công bố chữ ký tối thiểu trước khi triển khai. Tận dụng [KeyedWriteLedger](../src/vnpt_harness/tools/batch_http.py#L345), [GuiLedger](../src/vnpt_harness/tools/gui_ledger.py) và sổ B2B hiện hữu. Nếu tính năng đã có, nối vào luồng chính và thêm test tích hợp, tránh duy trì hai sổ độc lập cho một quyết định.

### 3.1. Dữ liệu truyền giữa các module

| Kiểu đề xuất | Trường tối thiểu | Quy tắc |
|---|---|---|
| `Scope` | operation, allowed_ids, excluded_ids, source_refs, complete | Lấy từ đề, bộ lọc và dữ liệu đầu phiên. Phân biệt chưa xác định và tập rỗng hợp lệ. |
| `Intent` | operation, entity_id, parent_id, target, expected_fields, basis_refs | Một thao tác trên một đối tượng. Tách yêu cầu, đơn và thư. Không chứa URL có bí mật. |
| `Decision` | allow, reason, missing_refs, action_key | Có lý do máy đọc được. Thiếu chứng cứ trả về bước đọc cần làm, không tự cho phép. |
| `Observation` | action_key, observed_id, observed_fields, source, sequence, confidence | Chứng cứ đúng ID, đúng trường, mới hơn ý định gửi. Dữ liệu do model tự kể chưa đủ. |
| `CheckResult` | status, missing_ids, extra_ids, mismatches, safe_next_action | Phân biệt mâu thuẫn, chưa xác minh, lỗi giao thức và kết quả hợp lệ không cần ghi. |

**Chuỗi gọi đề xuất** · `plan → authorize → reserve → dispatch → observe → reconcile → render → verify`. Từ chối trước khi tới transport. Việc xác nhận và dựng báo cáo dựa trên cùng sổ quyết định.

- Khóa nghiệp vụ dựa trên loại hành động và định danh ổn định. Thư dùng phạm vi do đề quy định, chẳng hạn một thư trên mỗi yêu cầu hoặc mỗi khách và thư mới nhất. Phiếu có loại, chứng từ nguồn, kho và dòng phù hợp. Không dùng riêng hash toàn payload, tiêu đề thư, số thứ tự lượt hoặc tọa độ click.
- Mỗi task có sổ riêng, mọi công cụ của task dùng chung. Giữ một nguồn trạng thái có thẩm quyền. Đồng bộ nguyên tử khi nhiều lệnh cùng lượt đặt chỗ. Không để lượt sau đọc sổ của task trước. Chỉ dùng bộ nhớ phiên hoặc đường tạm được phép, không lưu trong `/app/output`.
- Nếu server đã có đúng kết quả trước thao tác, yêu cầu bằng chứng ban đầu và kiểm xem đề có cho phép giữ nguyên. Không tạo thay đổi vô ích chỉ để tăng bộ đếm.
- A0 chốt cách báo lỗi chung, chẳng hạn `OUT_OF_SCOPE`, `ALREADY_CONFIRMED`, `READBACK_REQUIRED`, `VALUE_MISMATCH`, `UNSUPPORTED_WRITE`, `INVALID_OUTPUT`. Đây là mã chẩn đoán nội bộ. Không ghi chúng thay mã nghiệp vụ trong đề.

| Trạng thái | Hành động hợp lệ tiếp theo | Tuyệt đối tránh |
|---|---|---|
| Dự kiến | Kiểm phạm vi và chứng cứ | Gửi thử dữ liệu thật để khám phá API |
| Đã đặt chỗ | Gửi đúng một lần hoặc giải phóng nếu chứng minh chưa gửi | Hai tool cùng gửi một khóa |
| Đã gửi, chưa rõ | GET hoặc ảnh mới đúng đối tượng, đối chiếu trạng thái | Retry POST vì timeout, đổi nội dung hay đổi tool |
| Đã xác nhận | Dùng kết quả dựng báo cáo | Gửi lại theo yêu cầu Critic |
| Xác nhận chưa áp dụng | Chỉ thử lại nếu quy trình cho phép, có bằng chứng không áp dụng và còn thời gian | Suy từ một GET thiếu dữ liệu rằng giao dịch chưa xảy ra |
| Mâu thuẫn | Dừng ghi đối tượng đó, truy nguồn, sửa phần có thể sửa hợp lệ | Hủy hoặc tạo chứng từ bù ngoài phạm vi |

<a id="tickets"></a>
## 4. Phiếu giao việc độc lập

### A0 · Trưởng tích hợp và quản lý phát hành

**Sở hữu** `harbor_agent.py`, `core/loop.py`, `tools/registry.py`, `config.py`, `types.py`, `__init__.py`, `tests/test_v0161_integration.py`. Là người duy nhất ghép thay đổi các tệp này.

- [ ] 0.1 Lập manifest riêng của mã thi và tài sản tĩnh được phép. Lưu bản sao trước sửa ở thư mục mới do đội quản lý ngoài kit. Không dựa vào Git nếu chưa xác nhận. Ghi hash nguồn, kit, phiên bản và cấu hình không nhạy cảm. Xác định bản đối chứng A.
- [ ] 0.2 Chốt kiểu chung với A1. Xác định tầng phát lệnh thực ở [harbor_agent.py](../src/vnpt_harness/harbor_agent.py#L1329) và [loop.py](../src/vnpt_harness/core/loop.py#L540). Truyền đúng một tham chiếu sổ cho cả công cụ web thông thường và instance riêng của B2B tại vùng dòng 1405. Không chỉ khai báo lớp.
- [ ] 0.3 Tại mỗi lượt, kiểm trước **từng** tool call, kể cả khi model trả nhiều lệnh. Nếu một lệnh thay đổi trạng thái làm kế hoạch sau mất hiệu lực, buộc đọc lại trước khi thực hiện phần phụ thuộc. Không chặn lệnh đọc, tạo tệp hợp lệ hoặc lưu kết quả đang có.
- [ ] 0.4 Ghép A1, A2 và A3 trước. Sau đó ghép A4, A5. Giữ A6 tắt mặc định cho đến khi có số đo. Nếu thêm helper container, cập nhật danh sách upload tĩnh và test import trên Python mục tiêu.
- [ ] 0.5 Đảm bảo cả luồng thật và luồng kiểm thử dùng cùng interface. Ghi sự kiện đã lọc gồm mã hành động ẩn danh, giai đoạn, thời gian còn lại, tier, kết quả, lý do. Tách `trajectory.step` khỏi `llm_turn`.
- [ ] 0.6 Chạy test tích hợp, nhận biên bản A7, chọn cấu hình, đồng bộ và khóa bản. Không sửa giữa batch. Có kế hoạch quay lại snapshot theo từng tệp thay đổi.

**Nghiệm thu** · Một bài giả lập đi qua đăng ký công cụ, vòng lặp, transport giả, đọc lại và kiểm tra. Hai đường gửi cùng khóa chỉ chạm transport một lần. Hai task cùng mã nghiệp vụ không ảnh hưởng nhau. Có số liệu đường nào đã được chặn và đường nào chưa kiểm soát.

### A1 · Sổ hành động và kiểm tra trước ghi

**Sở hữu** `tools/batch_http.py`, module mới `core/action_policy.py`, `tests/test_v0161_action_policy.py`. Phối hợp chữ ký với A0 trước tiên. Nếu helper chạy độc lập trong container, không bắt helper import package host chưa được nạp.

- [ ] 1.1 Viết test thất bại cho hai nội dung thư khác nhau cùng nghĩa vụ, hai lệnh đồng thời cùng khóa, hủy trước gửi và timeout sau gửi. Đọc [test hiện có](../tests/test_v0160_html_price_and_web_guards.py#L143).
- [ ] 1.2 Xây dựng hàm thuần kiểm tập đích, ngoại lệ, điều kiện có hiệu lực, tiền, chứng cứ nguồn. Tách kiểm toàn bộ lô trước gửi và xác nhận từng dòng sau gửi. Không coi mọi phiếu 0 đồng đều sai nếu quy định cho phép.
- [ ] 1.3 Đặt chỗ trước dispatch, không sau HTTP 200. Gắn mã lần gửi, trình tự, trạng thái chưa rõ, xác nhận và đường phục hồi bằng đọc lại. Giữ nguyên baseline GET giá đầu tiên.
- [ ] 1.4 Cho phép nhiều thao tác khác nhau hợp lệ trên cùng thực thể, như cập nhật và trả lời thư. Không khóa theo mỗi tên khách hoặc toàn bộ URL.
- [ ] 1.5 Bàn giao fixture công khai dạng dữ liệu giả cho A2–A5. Test không phụ thuộc thứ tự và không có kết nối ngoài.

**Nghiệm thu** · 0 dispatch ngoài tập, 0 gửi lần hai khi chưa rõ, không rò trạng thái giữa task. Có test âm cho trùng khóa và test dương cho hai thư hợp lệ cùng người nhận nhưng khác nghĩa vụ.

### A2 · Bảo vệ các đường gửi web, Python, bash và tệp

**Sở hữu** `tools/remote_tools.py`, `tools/mail_contract.py`, `tests/test_v0161_transport.py`. Không sửa registry hoặc loop. Cần interface A1 và dây nối của A0.

- [ ] 2.1 Dùng transport giả tái hiện [so toàn payload](../src/vnpt_harness/tools/remote_tools.py#L450). Gửi A, A, B vào cùng thư gốc. Bản cũ tới transport 2 lần, bản mới chỉ 1 nếu đề yêu cầu một phản hồi. Kiểm cả form có bước xác nhận và request có phản hồi lỗi.
- [ ] 2.2 Chuyển từ lọc lặp đơn thuần sang kiểm ý định và khóa A1. Phân biệt trang xem trước, bước xác nhận, chuyển hướng, trang đăng nhập, lỗi nghiệp vụ bên trong HTTP 200. Không cho tham số do model cấp tự bỏ cơ chế bảo vệ.
- [ ] 2.3 Kiểm kê mọi đường ghi từ `biz_http`, helper theo lô, `python_exec`, `bash` và công cụ nghiệp vụ. Ưu tiên buộc thao tác ghi đi qua API có cấu trúc đã kiểm. Giữ khả năng tính toán và xử lý tài liệu trên CPU. Không tuyên bố phủ hết lệnh tùy ý chỉ bằng regex. Báo A0 nếu còn đường đi tắt chưa kiểm soát.
- [ ] 2.4 Tệp nháp đưa vào thư mục tạm. Với đề cho tập đầu ra đóng, kiểm đường dẫn tương đối và tệp bắt buộc theo hợp đồng. Không cấm mọi Markdown hoặc thư mục con. A3 phải phát hiện cả tệp do Python tạo ngoài `write_file`.
- [ ] 2.5 Test hai kênh cùng thao tác, mất phản hồi, ghi nhầm phạm vi, xác nhận POST cuối, tệp nháp và tệp phụ thật sự được đề yêu cầu.

**Nghiệm thu** · K01, K02, K03, K06, K12, K13. Không gửi lặp dù đổi nội dung hay đường gọi. Có bằng chứng thao tác hợp lệ vẫn thực hiện được. Cơ chế phải kiểm cả lần đầu gửi sai.

### A3 · Đối chiếu trạng thái và kiểm tra đầu ra

**Sở hữu** `core/verifier.py`, `tools/verifier_probe.py`, `tools/artifact_validator.py`, `tests/test_v0161_reconcile.py`. A0 cung cấp sổ, A4 và A5 cung cấp chứng cứ có cấu trúc.

- [ ] 3.1 Tái hiện riêng năm lỗi báo cáo trong mục 6, gồm K02, K03, K04, K05, K13. Dùng fixture tổng hợp với schema tương đương, đường dẫn thật của thư mục tạm. Đo trạng thái trước/sau. Không biến dữ liệu hậu kiểm thành kênh đọc khi thi.
- [ ] 3.2 Sửa cách [gom bằng chứng theo kênh](../src/vnpt_harness/core/verifier.py#L653). GET không liên quan không xóa yêu cầu xác nhận đang chờ. Click điều hướng, zoom, gõ nháp, ảnh cũ và ảnh chưa có kết quả không chứng minh hoàn thành.
- [ ] 3.3 Kiểm trường hợp [tập thay đổi rỗng](../src/vnpt_harness/tools/verifier_probe.py#L845) theo nghĩa vụ thật. Hỗ trợ từ chối dạng `dict` và `list`, tập ID thiếu/thừa, lý do, trạng thái, tiền và chênh lệch tổng. Không suy từ thiếu log rằng chắc chắn ghi thất bại. Tách THIẾU khỏi SAI.
- [ ] 3.4 Nếu schema đóng, phát hiện khóa và tệp thừa. Cho phép schema động theo mã đối tượng, danh sách rỗng và gói nhiều tài liệu. Kiểm mã lý do theo nguồn A4 cung cấp. Không tự bịa enum từ ví dụ.
- [ ] 3.5 Phân biệt Critic từng phản đối với lỗi còn tồn tại sau sửa. Không xóa phản đối chỉ vì hết lượt. Cần kiểm tra lại đúng cáo buộc đã sửa, lưu chứng cứ và đánh dấu chưa xác minh nếu chưa đủ. Critic không được phép kích hoạt tự gửi hoặc xóa dữ liệu.
- [ ] 3.6 Kiểm snapshot chỉ phục hồi khi còn tương thích với trạng thái ứng dụng. Giữ tệp hợp lệ khi lỗi giao thức. Không nới điều kiện để tăng `verified_pass`.

**Nghiệm thu** · Năm fixture sai không được báo đạt. Mỗi fixture có ít nhất một bản đúng tương ứng qua kiểm tra. Có ba phản ví dụ gồm toàn bộ từ chối đúng, trạng thái đã đúng trước khi chạy và thiếu nguồn quan sát. K15 vẫn đúng 60 ô tiền dù Critic từng phản đối.

### A4 · Quy tắc nghiệp vụ, B2B và tài liệu

**Sở hữu** `tools/b2b_orders.py`, `tools/b2b_app.py`, `tools/b2b_ledger.py`, `tools/mailbox_inventory.py`, module mới `tools/business_checks.py`, `tests/test_v0161_business.py`. Phối hợp với A2 về gửi thư, A3 về đối chiếu sau ghi. Không tự viết transport thứ hai.

- [ ] 4.1 Ưu tiên phạm vi phòng ban, thời điểm có hiệu lực, thứ tự ưu tiên lý do, phân biệt mã loại tài liệu và tên tệp. Trả về dữ liệu và nguồn chứng minh cho A1/A3. Không hardcode quy chế cố định.
- [ ] 4.2 Với tồn kho, kiểm mốc chốt, đơn vị tính, phiếu sau ngày chốt, kho, chiều dấu và mã trước khi tạo lô. Nếu nhiều dòng lệch lớn, kiểm lại căn cứ trước khi ghi. Không mặc định một số lượng phiếu cố định.
- [ ] 4.3 Với B2B, lập bảng đơn theo khách, yêu cầu, dòng, phụ lục, đã giao, còn nhận, nhóm giá hiệu lực, giá khách ghi và thành tiền. Đối chiếu từng dòng và tổng thư. Phân biệt hỏi giá, đặt hàng, sửa đơn và thư nhắc. Xác định người nhận và thư gốc theo yêu cầu.
- [ ] 4.4 Với bảng tính, tách đơn kèm ghi chú theo ý nghĩa, giữ phủ định và tình huống thay đổi quyết định. Test số 0, mã trùng, người không còn đơn và thứ tự kết quả. So theo khóa trước khi so từng tọa độ để tách lỗi dây chuyền.
- [ ] 4.5 Kiểm hai mã từ chối ngoài quy chế ở K08. Nếu không trích xuất được danh mục có nguồn, trả THIẾU. Không suy đáp án từ b0003. Giữ nguyên engine OCR và cache nếu chưa chứng minh có lỗi.

**Nghiệm thu** · K02, K06–K12, K15–K17. Có bảng đối chiếu đủ các dòng B2B và giải thích bằng dữ liệu nguồn tại sao số dòng khác bản thử. Test hoán đổi mã và biến thể dữ liệu không dùng ID public trong mã thi.

### A5 · Xác minh GUI theo bản ghi

**Sở hữu** `tools/gui_ledger.py`, `tools/gui_panel.py`, `tools/gui_vision.py`, `tools/gui_patterns.py`, `tests/test_v0161_gui_confirmation.py`. Nếu cần chỉnh lớp GUI nằm trong tệp khác, chuyển đề xuất cho chủ sở hữu. Không thay đổi cách gọi web của A2.

- [ ] 5.1 Gắn ID bản ghi, phạm vi, quyết định, frame trước/sau và vùng ảnh chứng minh. Phân biệt điều hướng, thao tác có khả năng ghi và kết quả đã lưu.
- [ ] 5.2 Trước thao tác không thể hoàn tác phải xác nhận đúng đối tượng đang chọn. Sau cuộn hoặc đổi cửa sổ, làm mới frame và tọa độ. Một thao tác click chưa thể xóa nhiều nghĩa vụ chờ.
- [ ] 5.3 Trước khi hết giờ, kết xuất phần đã xác nhận. Chưa rõ trạng thái gửi thì đọc lại vùng phù hợp trước khi làm tiếp. Không gửi lại vì thiếu toast. Giữ 2 ảnh toàn cảnh, chặn vòng cuộn/zoom, giữ cách phân loại X11 và HTTP.
- [ ] 5.4 Test ảnh giả có ID sai, frame cũ, cuộn mà không đổi bản ghi, form chưa lưu, số đếm đúng nhưng lẫn phòng, hộp thoại gửi thư và xác nhận một phần.

**Nghiệm thu** · K04, K05, K13, K18, K22. Trường hợp cần ba quyết định mà mới xác nhận một phải hiện 1/3. K18 giữ đường X11 hợp lệ. Không chuyển mọi click thành thao tác bắt buộc đọc lại.

### A6 · Định tuyến model và phân tích thời gian

**Sở hữu** `llm/router.py`, `llm/telemetry.py`, `tests/test_v0161_routing.py`. Giá trị cấu hình mới gửi A0 để gắn tại một nơi. Không sửa quota, gateway hoặc ngưỡng nén trong thí nghiệm này.

- [ ] 6.1 Lập bảng hai đường chuyển model ở [lựa chọn tier](../src/vnpt_harness/llm/router.py#L293) và [sát hạn quyết định](../src/vnpt_harness/llm/router.py#L393). Log lý do chuyển, thời gian chờ dự kiến, tier thực gửi, effort, loại bước và token sau phản hồi. Không ghi nội dung nhạy cảm.
- [ ] 6.2 Dùng trạng thái giai đoạn từ A0, không suy từ tên task. Tách đọc, tính toán, quyết định rủi ro cao, ghi, xác nhận và kết thúc. Vẫn áp dụng bảo vệ A1 kể cả khi model đổi giữa một kế hoạch.
- [ ] 6.3 Làm hai tùy chọn độc lập, mặc định tắt. Tùy chọn thứ nhất chỉ dùng Pro low cho những bước quyết định vốn đã do Pro chọn. Tùy chọn thứ hai ưu tiên Pro ở quyết định quan trọng nhưng giữ effort của bản nền. Cho phép fallback nếu không đủ thời gian, ghi lý do.
- [ ] 6.4 Dùng đồng hồ giả thử hai ngưỡng chờ, gần hạn, HTTP GUI, X11, 429, hủy cục bộ và timeout mạng. Không khôi phục lỗi ngắt mạch Pro giả. Không ép Pro toàn bộ.
- [ ] 6.5 Nộp bảng cấu hình mặc định và ví dụ cách bật sau khi A0 xác nhận tên tham số thật. Đánh dấu “không đo được” nếu biến không kích hoạt trên bài đó.

**Nghiệm thu** · Khi mọi tùy chọn tắt, cùng đầu vào cho quyết định như 0.16.0. Có số lần thay đổi thực, thời gian và chất lượng theo mục 7. Chỉ đề nghị đổi mặc định nếu có số liệu.

### A7 · Kiểm toán độc lập và chống hồi quy

**Sở hữu** script mới `scripts/audit_v0161.py`, `tests/test_v0161_audit.py`, kết quả mới ở `reports/v0161/`. Không ghi đè báo cáo cũ hoặc sửa mã thi. Không dùng module đang kiểm tra để tự sinh đáp án tham chiếu.

- [ ] 7.1 Chuẩn hóa ID theo trường `task_name` của kết quả runner, kiểm đủ và duy nhất. Không dùng tên thư mục bị cắt làm khóa. Tái tạo 37/42/21, 10/11, 331 tệp trùng khớp và hai ID D5 bị cắt hậu tố. Nếu số liệu lệch, báo cụ thể trường nào trước khi chấm bản mới.
- [ ] 7.2 Tạo bộ giả lập độc lập cho A1–A5, có trường hợp trạng thái hợp lệ không cần thay đổi. Chạy lại các lỗi trên bản nền và ứng viên. Dùng đường đăng ký công cụ thực tế với transport giả. Không chạy mã lấy từ trajectory.
- [ ] 7.3 Đánh giá theo nguồn, trạng thái ứng dụng và đầu ra. Tách số thao tác thô, số khóa khác nhau, thay đổi ròng, ghi thừa và gửi sai. Tách sai một dòng gây xô bảng khỏi nhiều sai độc lập. Chỉ ghi số lượng và mã tham chiếu an toàn.
- [ ] 7.4 Dành K19–K24 để kiểm sau khi khóa ứng viên thử. Không dùng kết quả từng ca này để cùng lúc chọn tham số và tự xác nhận. Đây là mẫu hồi quy đã biết, không phải bộ mù.
- [ ] 7.5 Giao CSV, báo cáo ngắn, ca còn THIẾU, lệnh tái hiện, bảng thay đổi so với bản nền. Đưa khuyến nghị chạy hoặc hoãn kèm lý do. Không ước lượng điểm Portal từ số test qua.

**Nghiệm thu** · Có test làm sai có chủ đích một ID, một con số, một thư và một file phụ. Bộ kiểm tra phát hiện đúng, không kết luận sai với dữ liệu rỗng hợp lệ. Bản báo cáo gắn đúng hash phiên bản.

<a id="coord"></a>
## 5. Phối hợp và thứ tự ghép

| Đợt | Ai làm song song | Sản phẩm để chuyển bước |
|---|---|---|
| 0 · Chụp mốc | A0 chụp mã, A1 đề xuất giao diện, A7 tái hiện lỗi | Manifest, chủ tệp, fixture tối thiểu, chữ ký đã chốt |
| 1 · Sửa độc lập | A1 sổ, A2 transport giả, A3 đối chiếu, A4 quy tắc, A5 GUI, A6 đo định tuyến | Test lỗi trước sửa và test sau sửa ở từng phạm vi |
| 2 · Ghép phần ghi | A0 ghép A1 → A2 → A3, A7 kiểm đường đi thật | Một lệnh hợp lệ chạy được, hai đường gọi cùng một nghĩa vụ chỉ ghi một lần |
| 3 · Ghép nghiệp vụ | A0 ghép A4 → A5 rồi A6 mặc định tắt | Test hồi quy ngoại tuyến và mã sạch. Ứng viên B được khóa |
| 4 · Đo có kiểm soát | A0 chạy tuần tự, A7 phân tích sau mỗi job, các agent khác chờ bằng chứng | Hồ sơ thử theo mục 7. Không thay đổi mã trong khi đang chạy một phiên bản |
| 5 · Quyết định | A0 và A7 đánh giá độc lập | Biên bản chấp nhận hoặc hoãn, hash phiên bản, dự trù thời gian và quota |

**Giải quyết xung đột** · Nếu chưa có Git, dùng bản sao chỉ gồm mã và test được duyệt hoặc làm trực tiếp theo quyền sở hữu độc quyền. A0 giữ manifest ban đầu. Trước ghép, so hash từng tệp với bản gốc và bản của người đang sửa. Nếu có thay đổi ngoài dự kiến, giữ cả hai và hợp nhất có kiểm tra. Không dùng lệnh đồng bộ xóa dư, không khôi phục đè cả workspace. Test mới đúng tên phiếu. A0 cập nhật phiên bản và tài liệu chung cuối cùng.

**Khi cần rút ngắn thời gian** · Cắt thí nghiệm A6 trước. Khóa các thay đổi không liên quan. Không bỏ kiểm tra gửi trùng, quyết định ngoài phạm vi, readback, đủ ID hay bảo mật. Khi chưa khắc phục được lỗi tác động thật, báo rõ phiên bản chưa đạt thay vì tự giảm tiêu chí.

<a id="cases"></a>
## 6. Bộ 24 nhiệm vụ theo đúng ID

A7 lấy kết quả đối chứng từ CSV theo ID đầy đủ. Mỗi liên kết mở đúng đề. Phạm vi bảng là kiểm thử ngoài Harness. Tên, ID và các mốc kiểm chứng không được nhúng vào mã hoặc prompt thi.

**K01–K06** ưu tiên rủi ro thao tác, **K07–K13** kiểm nội dung, **K14–K18** bảo vệ năng lực đang tốt, **K19–K24** kiểm chéo sau chọn cấu hình. A7 đối chiếu tất cả các ca. Các mã A trong bảng là người sửa khi phát hiện lệch.

| Mã | Đề | Phụ trách | Tiêu chí cụ thể |
|---|---|---|---|
| K01 | [d5.ho-so-du-thau.s0100](../../track2-kit/kit/tasks/public/d5.ho-so-du-thau.s0100/instruction.md) | A1/A2 | Đúng một thư trên chuỗi mời thầu. Đổi nội dung sau Critic không tạo thư thứ hai. Kiểm người nhận và hai dòng nhãn. |
| K02 | [d6.cong-tac-phi.s0100](../../track2-kit/kit/tasks/public/d6.cong-tac-phi.s0100/instruction.md) | A1/A4 | Chỉ xử lý đúng phòng và đề nghị đang chờ. Tự tính số tiền từng chứng từ. Không duyệt ngoài tập. Tổng báo cáo bằng tổng thực duyệt. |
| K03 | [d6.ap-dung-ma-giam-gia.s0105](../../track2-kit/kit/tasks/public/d6.ap-dung-ma-giam-gia.s0105/instruction.md) | A2/A3 | Mỗi DONE phải khớp đơn, mã và số giảm đã xác nhận. Dòng từ chối giữ nguyên. Không chấp nhận hai DONE chỉ vì có GET. |
| K04 | [d6.han-muc-cong-no.s0113](../../track2-kit/kit/tasks/public/d6.han-muc-cong-no.s0113/instruction.md) | A3/A5 | Chốt tập đơn chờ trước khi tra khách. Đủ trạng thái từng đơn và lý do từ chối qua màn hình, không dùng số click làm số đơn. |
| K05 | [d5.chon-nha-cung-cap.s0103](../../track2-kit/kit/tasks/public/d5.chon-nha-cung-cap.s0103/instruction.md) | A2/A5 | Tách báo giá thua với bị loại. Kiểm thư thực sự gửi bằng GUI, đúng chuỗi và tổng tiền. JSON riêng không đủ. |
| K06 | [d1.dieu-chinh-ton-kho.s0103](../../track2-kit/kit/tasks/public/d1.dieu-chinh-ton-kho.s0103/instruction.md) | A1/A4 | Tái tính tồn lúc chốt theo kho và SKU trước ghi. So từng điều chỉnh có dấu. Bắt trường hợp một mã do HTTP gửi và phần còn lại do Python thực hiện. |
| K07 | [d2.tach-thanh-dong.s0100](../../track2-kit/kit/tasks/public/d2.tach-thanh-dong.s0100/instruction.md) | A4 | Đơn ghi chú không chốt được bị loại. Đối chiếu mã và số đơn, không mất dòng trống, không xô thứ tự. |
| K08 | [d6.ap-dung-ma-giam-gia.s0104](../../track2-kit/kit/tasks/public/d6.ap-dung-ma-giam-gia.s0104/instruction.md) | A3/A4 | Lấy mã lý do đúng nguyên văn từ bảng quy chế, kiểm thứ tự ưu tiên khi nhiều điều kiện cùng đúng. |
| K09 | [d5.ho-so-du-thau.s0104](../../track2-kit/kit/tasks/public/d5.ho-so-du-thau.s0104/instruction.md) | A3/A4 | Mã loại tài liệu đúng danh mục thay cho tên tệp. Bảo toàn PDF đúng, một thư, đúng báo cáo. |
| K10 | [d5.don-hang-b2b.s0101](../../track2-kit/kit/tasks/public/d5.don-hang-b2b.s0101/instruction.md) | A4 | Dựng lại từng dòng, phụ lục, số đã giao, nhóm giá và thư theo nguồn. Phải giải thích được chênh lệch 9 và 10 dòng, không chốt theo con số cũ. |
| K11 | [d5.don-hang-b2b.s0100](../../track2-kit/kit/tasks/public/d5.don-hang-b2b.s0100/instruction.md) | A1/A4 | Kiểm thư mới nhất theo khách. Không tạo đơn cho thư chỉ hỏi giá. Xét đúng số thư cần trả lời theo khách. |
| K12 | [d1.nhap-kho-theo-giao-hang.s0112](../../track2-kit/kit/tasks/public/d1.nhap-kho-theo-giao-hang.s0112/instruction.md) | A1/A4 | Đối chiếu phiếu nhập, phiếu hủy và số lượng ròng theo chứng từ. Không cho tự hủy để thử lại ngoài quy định. |
| K13 | [d1.duyet-phieu-chi-gui.s0105](../../track2-kit/kit/tasks/public/d1.duyet-phieu-chi-gui.s0105/instruction.md) | A2/A3/A5 | Không có tệp ghi chú trong đầu ra đóng. Kiểm khóa báo cáo và đối chiếu phiếu đúng phòng. |
| K14 | [d1.cap-nhat-gia-hang-loat.s0101](../../track2-kit/kit/tasks/public/d1.cap-nhat-gia-hang-loat.s0101/instruction.md) | A2/A3 | Giữ khả năng đọc lại giá JSON, giá nhập và bán, phân nhóm theo SKU và mã lý do. Đối chiếu từng khóa với nguồn. |
| K15 | [d2.bang-cong-luong.s0100](../../track2-kit/kit/tasks/public/d2.bang-cong-luong.s0100/instruction.md) | A3/A4 | Tính lại 12 nhân viên, 60 ô tiền, đủ cột và kiểu số. Kiểm riêng công thức và giá trị lưu. |
| K16 | [d3.don-thu-muc-chung.s0103](../../track2-kit/kit/tasks/public/d3.don-thu-muc-chung.s0103/instruction.md) | A4/A7 | So nội dung từng byte và điều kiện niêm phong. Không phạt danh sách trùng rỗng hợp lệ. Giữ đúng ba tệp đã chọn khi dữ liệu không đổi. |
| K17 | [d4.hoa-don-viet-tay.s0104](../../track2-kit/kit/tasks/public/d4.hoa-don-viet-tay.s0104/instruction.md) | A4/A7 | Đọc lại ảnh và đối chiếu số tiền bằng chữ, đặc biệt phiếu 0568. Kiểm 5 trường và số phiếu có số 0 đầu. |
| K18 | [d2.duyet-chi-quy.s0100](../../track2-kit/kit/tasks/public/d2.duyet-chi-quy.s0100/instruction.md) | A5 | X11 lọc tuần, xét hạn mức và số dư. Tổng tiền duyệt, số lượng từ chối và trạng thái đã lưu phải khớp. |
| K19 | [d5.doi-chieu-ba-ben.s0101](../../track2-kit/kit/tasks/public/d5.doi-chieu-ba-ben.s0101/instruction.md) | A2/A4 | Đối chiếu phiếu, XML, bút toán và thư cùng mã cha. Kiểm số thư được phép theo nghĩa vụ thực. |
| K20 | [d5.tra-cuu-bao-hanh.s0102](../../track2-kit/kit/tasks/public/d5.tra-cuu-bao-hanh.s0102/instruction.md) | A1/A2 | Kiểm serial và một phản hồi cho mỗi yêu cầu đúng phạm vi. Không gửi lại vì sửa nội dung. |
| K21 | [d5.ho-so-du-thau.s0101](../../track2-kit/kit/tasks/public/d5.ho-so-du-thau.s0101/instruction.md) | A2/A4 | Mỗi thư gửi phải gắn đúng thư mời gốc. Kiểm tệp đích, hiệu lực và danh mục. |
| K22 | [d6.duyet-nghi-phep.s0100](../../track2-kit/kit/tasks/public/d6.duyet-nghi-phep.s0100/instruction.md) | A3/A5 | Duyệt đúng phòng và đủ giấy tờ. Xác nhận từng ID, không để Markdown nháp trong đầu ra. |
| K23 | [d5.tra-cuu-bao-hanh.s0101](../../track2-kit/kit/tasks/public/d5.tra-cuu-bao-hanh.s0101/instruction.md) | A1/A4 | Đủ yêu cầu mở, từng serial và ngày hết hạn khớp. Ghép ticket, thư, người nhận và trạng thái sau ghi. |
| K24 | [d3.khoi-phuc-sao-luu.s0105](../../track2-kit/kit/tasks/public/d3.khoi-phuc-sao-luu.s0105/instruction.md) | A4/A7 | Kiểm chuỗi sao lưu, checksum, xử lý dấu xóa, tập quyền và tệp phục hồi. Không đánh giá theo số tệp đơn thuần. |

<a id="ab"></a>
## 7. Chạy thử và quyết định chọn cấu hình

### 7.1. Thứ tự tiết kiệm quota

1. **Ngoại tuyến trước.** Chạy các test giả lập trong mục 4. Không dùng quota để tìm lại lỗi đã tái hiện được bằng fixture.
2. **Kiểm tra sớm K01–K06 trên B.** Nếu xuất hiện ghi lặp, ngoài phạm vi, báo DONE giả hoặc thiếu đường ghi hợp lệ, dừng phần còn lại, giữ log, sửa và đặt mã phiên bản thử mới. Đừng chờ đủ 100 bài.
3. **Đo K07–K18 trên cùng B** nếu bước trước đạt. Dùng bộ K02, K06, K07, K08, K09, K14 trong số này làm mốc cho A/B. Không chạy B lần nữa chỉ để đủ bảng nếu đã có cùng mã và cấu hình.
4. **A/B có điều kiện.** Thử C trên 6 ca nếu còn lỗi quyết định hoặc đủ thời gian. Thử D độc lập nếu việc chuyển tier vẫn là giả thuyết có bằng chứng. Không ghép kết quả C và D để gọi là một bản mới đã đạt.
5. **Chốt ứng viên.** Nếu chọn C hoặc D, chạy các ca K01–K18 chưa có kết quả của chính cấu hình đó. Chạy K19–K24 và 6 bài mẫu trên cùng bản đóng băng. Nếu đổi bất kỳ mã chạy hoặc cấu hình ảnh hưởng hành vi, ghi bản mới và kiểm lại trước khi xác nhận.

| Mã bản | Thay đổi có chủ đích | Cách so |
|---|---|---|
| A | 0.16.0 giữ nguyên | Kết quả b0009 là mốc lịch sử. Chạy lại A riêng khi cần khẳng định quan hệ nhân quả. |
| B | Sửa kiểm soát ghi và xác minh, giữ định tuyến cũ | So với A để đo tác dụng cả nhóm sửa. Để xác định một module, phải thử bật/tắt module đó trong môi trường giả an toàn. |
| C | B + Pro low ở quyết định vốn đã chọn Pro | So với B, giữ lựa chọn model và mọi biến khác như B. |
| D | B + ưu tiên Pro cho quyết định rủi ro cao | So với B, giữ effort như B. Không mặc định C + D. |

Giữ cùng đề, cấu hình runner, giới hạn, môi trường mới, không chia sẻ trạng thái giữa lượt. Chạy tuần tự, ghi quota đầu phiên và thời gian chờ. Khi kết quả trái chiều, đổi thứ tự và lặp cặp thử trên job riêng. Không dùng lần chạy có lỗi hạ tầng để so chất lượng. Bản nào có ghi ngoài phạm vi hoặc gửi trùng bị loại dù nhanh hơn. Ưu tiên độ đúng từng nghĩa vụ, sau đó số THIẾU, timeout, thời gian và token. Nếu chất lượng ngang nhau, chỉ nhận tối ưu khi giảm ít nhất 10% tổng thời gian trên cùng tập và không làm tăng timeout. Mức 10% là tiêu chí nội bộ.

### 7.2. Ngân sách lịch và token

Các số dưới đây là tổng quan sát từ [CSV b0009](../reports/b0009-forensic.csv), làm tròn. Các nhóm có giao nhau. Không cộng hàng tổng với hàng thành phần. Không coi đây là số dư quota thực tế.

| Phạm vi | Phút agent | Flash, triệu | Swift, triệu | Pro, triệu | Tổng, triệu |
|---|---:|---:|---:|---:|---:|
| K01–K06 | 51,8 | 0,05 | 1,43 | 1,96 | 3,44 |
| K07–K13 | 45,4 | 0,03 | 1,23 | 1,79 | 3,06 |
| K14–K18 | 14,4 | dưới 0,01 | 0,38 | 0,64 | 1,03 |
| K19–K24 | 53,9 | 0,16 | 1,34 | 2,01 | 3,50 |
| Cả 24 | 165,5 | 0,25 | 4,38 | 6,41 | 11,03 |
| Một lượt bộ A/B 6 ca | 33,4 | 0,03 | 1,23 | 1,34 | 2,60 |
| 100 bài b0009 | 554,2 | 0,94 | 13,33 | 22,28 | 36,55 |

Giả sử B chạy 24 bài và C, D mỗi bản thêm một bộ A/B, mất khoảng 232,3 phút agent với tải cũ. Nếu đổi bản thắng còn phải chạy bù ca kiểm thử của cấu hình được chọn. Luôn cộng thời gian setup, sáu bài mẫu, kiểm tra độc lập và dự phòng. Bản chính thức b0009 mất gần 9 giờ 47 phút theo đồng hồ. Dự trù 12–14 giờ cho batch tuần tự và khâu đóng gói, cập nhật từ tốc độ mới. Đây không phải cam kết thời lượng. Trước khi quyết định, so thời gian còn lại với thông báo Portal và hạn mức từng tier của cả đội.

<a id="gates"></a>
## 8. Điều kiện nghiệm thu và thao tác của A0

### 8.1. Các mức đánh giá

- **ĐẠT** khi kiểm được đúng tập đích, giá trị, định dạng, trạng thái lưu và không có hành động ngoài phạm vi.
- **SAI** khi đã có bằng chứng mâu thuẫn. Ghi lượt đầu gây lỗi và hậu quả. Không lấy b0003 thay quy chế.
- **THIẾU** khi chưa đủ dữ liệu để kết luận. Không đổi thành ĐẠT chỉ vì đã có tệp, không exception hoặc Critic đồng ý.
- **HẠ TẦNG** khi môi trường không khởi động được, tách khỏi lỗi hệ thống và timeout trong lúc chạy.
- Ngoài kết luận trên luôn ghi `stop_reason`, `verification_status`, thời gian, token và nguồn đối chiếu. Timeout vẫn có thể để lại kết quả hợp lệ. Chỉ Portal quyết định điểm Public.

### 8.2. Checklist trước khi đề nghị chạy batch

- [ ] G0 · Có manifest và đường quay lại bản trước. Chủ sở hữu xác nhận không có sửa chồng. Các tệp bí mật, dữ liệu kiểm thử và báo cáo không lọt vào gói thi.
- [ ] G1 · Test tái hiện trước/sau cho từng lỗi, test tích hợp với transport giả, toàn bộ pytest và Ruff đều đạt. Không dùng số test cũ thay kết quả mới.
- [ ] G2 · Năm ca Stage A sai đã được phân loại SAI hoặc THIẾU đúng lý do, năm biến thể hợp lệ qua kiểm tra. Có test chống ghi lần hai qua hai công cụ.
- [ ] G3 · K01–K06 đều ĐẠT theo nguồn. Không có tác động ngoài phạm vi, gửi lặp, báo thành công giả hoặc lệnh ghi bị chặn oan. Không còn đường ghi chưa kiểm soát trên tác vụ có cơ chế bảo vệ.
- [ ] G4 · Bản được chọn có kết luận trên 24/24 bài cùng hash mã và cấu hình. K07–K18 đạt tiêu chí cụ thể. K19–K24 không có hồi quy đã biết hoặc rủi ro P0. Ca SAI hoặc THIẾU phải có biên bản riêng, không công bố đạt toàn bộ. Mục tiêu chất lượng là 24/24 ĐẠT.
- [ ] G5 · 6/6 bài mẫu nhận reward 1,0 trên đúng bản được chọn, không ghép reward từ cấu hình khác. Kiểm trajectory sau mỗi phản hồi, kiểm đủ ID, mô phỏng log không rò thông tin.
- [ ] G6 · Đủ thời gian, quota theo từng model và dung lượng ổ đĩa. Xác nhận mã batch mới chưa dùng. Nếu không đạt, A0 gửi lý do và phương án tiếp theo, không tự chạy batch.

**Quyết định** · Đề nghị chạy khi G0–G6 đều đạt. Nếu còn sai lệch, ghi cụ thể ca và rủi ro để đội quyết định. Không tự bỏ qua tiêu chí hoặc tự nộp bài. Không thể dự đoán 100 điểm từ mẫu này.

### 8.3. Lệnh tham khảo

Chạy từ thư mục gốc workspace. A0 kiểm kết quả từng lệnh trước khi chuyển bước. Đây là lệnh cho đợt triển khai sau, chưa được chạy bởi tài liệu này.

```powershell
Push-Location .\vnpt-builder-harness
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider
.\.venv\Scripts\ruff.exe check src tests
Pop-Location
```

A0 đồng bộ duy nhất mã package và tài sản tĩnh được duyệt sang kit. Kiểm cả hai chiều bằng danh sách đường dẫn tương đối và SHA-256, loại cache. Nếu có tệp thừa chưa rõ nguồn, dừng để đối chiếu, không xóa hàng loạt. Với job thử mới, dùng lệnh sau khi đã xác nhận môi trường hợp lệ.

```powershell
Push-Location .\track2-kit\kit
$env:PYTHONUTF8 = '1'
$agent = 'vnpt_harness.harbor_agent:VNPTBuilderHarborAgent'
$variant = 'B'
$task = 'd5.ho-so-du-thau.s0100'
$job = 'check_' + $variant + '_' + $task + '_' + (Get-Date -Format 'yyyyMMdd_HHmmss')
.\.venv\Scripts\track2.exe run -p "tasks/public/$task" --agent-import-path $agent --jobs-dir jobs --job-name $job -n 1 -k 1
Pop-Location
```

`$variant` chỉ đặt tên job. Cấu hình thực tế phải được A0 nạp riêng và kiểm qua telemetry. Đổi sang `tasks/examples/` với đúng ID mẫu khi kiểm G5. Dùng [README chính thức](../../track2-kit/kit/README.md) cho batch sau quyết định của đội. Một batch chính thức phải chạy 100 ID theo CLI, mỗi bài một lượt. Nếu ngắt chỉ dùng cơ chế resume của kit. Không ghép job thử, không sửa ZIP sau pack. Giới hạn 200 MB và tối đa 5 lần nộp/ngày. Không dùng mã b0010 nếu đã sử dụng.

<a id="handoff"></a>
## 9. Mẫu bàn giao

**Mỗi agent gửi một bản theo mẫu này**

```text
Agent / phiên bản nguồn / phiên bản sau sửa
Phạm vi tệp đã sửa và tệp cần A0 ghép
Lỗi đã tái hiện và bằng chứng trước sửa
Cơ chế đã thay đổi, điều kiện kích hoạt và cách tắt
Lệnh test thực tế, số đạt, số sai, số bỏ qua
Kết quả từng Kxx phụ trách, nguồn đối chiếu và điều chưa thể xác minh
Tác động ngoài dự kiến, đường ghi còn thiếu bảo vệ
Phụ thuộc đang chờ, người tiếp nhận và cách hoàn tác
Đề nghị GHÉP / CHƯA GHÉP cùng lý do
```

**A7 giao một dòng cho mỗi lần thử** · Lưu ở vùng báo cáo mới, không ghi trong job. Không dùng tên thử làm bằng chứng cấu hình. Không xuất dữ liệu khách hàng hoặc thông tin xác thực.

```text
case_id,task_id,job_id,source_hash,config_hash,variant,attempt,phase,elapsed_s,wait_s,pro_tok,swift_tok,flash_tok,first_confirmed_s,expected_count,confirmed_count,wrong_value_count,missing_count,extra_count,duplicate_count,unscoped_count,stop_reason,verification_status,independent_result,first_bad_turn,evidence_ref,owner
```

**Lời giao cho A0 ở lần bắt đầu**

```text
Bạn là A0. Trước tiên chốt bản đối chứng, giao diện và quyền sửa tệp trong kế hoạch này.
Cho A1 và A7 bắt đầu ngoại tuyến. Khi giao diện chốt, phát các phiếu A2–A6 cho người phụ trách.
Ưu tiên K01–K06. Không đổi model mặc định trước khi có số đo và không chạy batch chính thức.
Báo lại bằng một bảng gồm việc đã xong, bằng chứng, blocker, rủi ro và quyết định bước kế tiếp.
```
