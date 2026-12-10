# Báo cáo Day 24 · Track 3 · Tran Tuan Dang · 2A202603618

Fork: https://github.com/TunDangg/K5-L3A-Track3-Day24-TranTuanDang-2A202603618-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `907036c` (2026-12-10T04:31:18Z), trước lần chạy `fault=0` đầu tiên lúc 2026-12-10T04:31:32Z trong `results/runs.csv`

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Không có lỗi tiêm nên không có retry; lần chạy dev cho thấy 524 request, mỗi request là một (case, tool, args) khác nhau nên `server_calls` = `requests` = 524 |
| `fault=0.05` | khoảng 28 (15–40) | 0 | Mỗi lần gọi lỗi độc lập với xác suất p. Số retry kỳ vọng mỗi request = p + p² (tối đa 2 retry) → 524 × 0,0525 ≈ 27,5. Request chỉ thất bại hẳn khi 3 lần liền lỗi: p³ = 0,000125 → 524 × p³ ≈ 0,07, gần như chắc chắn không case nào hỏng |
| `fault=0.2` | khoảng 126 (100–150) | 0 theo cột CLI; khoảng 4 case bị hạ cấp | Retry kỳ vọng = 524 × (0,2 + 0,04) ≈ 126. Xác suất request thất bại hẳn = 0,2³ = 0,8% → 524 × 0,008 ≈ 4,2 request. Agent dùng `try_call` nên lỗi không raise ra CLI: cột `fallback_cases` vẫn 0, còn khoảng 4 case sẽ tự hạ cấp thành `insufficient_evidence` (trace `DEGRADED_TOOL_TRANSIENT`), `failures` ≈ 4 transient. `requests` có thể giảm nhẹ dưới 524 vì case hạ cấp ở `get_order` không gọi tiếp |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

| Điều kiện | Dự đoán | Đo được | Đúng/sai |
|---|---|---|---|
| `fault=0` | `retries` 0, `fallback_cases` 0, `server_calls` = `requests` = 524 | `retries` 0, `fallback_cases` 0, 524 / 524 | Đúng |
| `fault=0.05` | `retries` ≈ 28 (15–40), không request nào lỗi hẳn | `retries` 21, `failures` 0, 100/100 verifier `PASS` | Đúng (21 nằm trong khoảng; thấp hơn kỳ vọng 27,5 do ngẫu nhiên) |
| `fault=0.2` | `retries` ≈ 126, khoảng 4 request lỗi hẳn → khoảng 4 case hạ cấp, `fallback_cases` = 0 | `retries` 129, `failures` 7 transient, 7 case hạ cấp, `fallback_cases` 0, `requests` 504 | Cơ chế đúng, số case hạ cấp sai (7 so với 4) |

Chỗ sai và cơ chế:

1. **Số request lỗi hẳn ở `fault=0.2`: 7, dự đoán khoảng 4.** Mỗi request chỉ lỗi hẳn khi cả 3 lần
   thử đều lỗi (0,2³ = 0,8%). Với 504 request, số lỗi hẳn xấp xỉ phân phối Poisson trung bình
   504 × 0,008 = 4,03; xác suất gặp ≥ 7 là khoảng 11%. Lệch này là do ngẫu nhiên của lỗi tiêm, không
   phải do cơ chế retry khác dự đoán. Muốn kết luận chắc hơn cần chạy lặp nhiều lần, bài này chỉ chạy
   mỗi điều kiện một lần.
2. **Không dự đoán được nhãn trace khi `get_order` lỗi.** Hai case (L3A_MOCK_047, L3A_MOCK_095) lỗi
   ngay ở `get_order`, nên không có evidence nào để trích. Output vẫn đúng hướng
   (`insufficient_evidence`, confidence 0,2, không hoàn tiền), nhưng verifier bắt invariant "output
   phải có ít nhất một ref" trước, nên trace ghi `DOWNGRADED_NO_EVIDENCE` thay vì
   `DEGRADED_ORDER_SOURCE_UNAVAILABLE`. Đây là nhãn kém chính xác, không phải kết luận sai; nhãn đúng
   (tool lỗi) vẫn có trong `attributes.failed_tools = get_order`.
3. **`requests` giảm từ 524 xuống 504 (−20)**, đúng hướng đã dự đoán: case hạ cấp sớm (lỗi ở
   `get_order`, `get_order_items`) không giao việc cho các agent sau, nên không gọi tiếp các tool đó.

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `a03273f1bacd` | 524 | 524 | 0 | 0 | 0 |
| `fault=0.05` | `a03273f1bacd` | 524 | 545 | 21 | 0 | 0 |
| `fault=0.2` | `a03273f1bacd` | 504 | 633 | 129 | 7 | 0 |
| `final` (server không lỗi) | `a03273f1bacd` | 524 | 524 | 0 | 0 | 0 |

Cả 4 lần chạy dùng cùng một `workflow.py` (`workflow_sha` giống nhau). Hai dòng `dev` đầu tiên
trong `runs.csv` là lần chạy khi viết code, không thuộc thí nghiệm. Ngoài `runs.csv`, mình đếm mã
`verification_completed` trong trace ngay sau mỗi lần chạy (trace bị ghi đè ở lần sau):
`fault=0`: 100 `PASS`; `fault=0.05`: 100 `PASS`; `fault=0.2`: 93 `PASS`, 7 case hạ cấp.

Vì sao cột `fallback_cases` luôn là 0: cột này chỉ đếm case mà `solve_case` raise `GatewayError` ra
CLI. Agent của mình gọi tool bằng `gateway.try_call`, nên khi một nguồn lỗi hẳn, coordinator tự hạ
cấp case thành `insufficient_evidence` thay vì raise. Số case bị ảnh hưởng thật vì vậy phải đọc ở
cột `failures` (số request lỗi hẳn) và ở trace (`DEGRADED_*` / `DOWNGRADED_*`).

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? Ở `fault=0.05`, retry che hết: 21 lần gọi bị lỗi 503
  đều thành công ở lần thử lại, `failures` = 0, 100/100 case `PASS`. Ở `fault=0.2`, retry che được
  phần lớn nhưng không hết: 129 retry, 7 trên 504 request (1,4%) vẫn lỗi sau 3 lần thử, làm 7/100
  case bị hạ cấp. Lý do: với tối đa 3 lần thử, tỉ lệ lỗi còn lại là p³, tức 0,0125% ở p = 0,05
  nhưng 0,8% ở p = 0,2, tăng 64 lần khi p tăng 4 lần.
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? `requests` đếm lời
  gọi logic của agent; `server_calls` đếm số lần thật sự gửi tới server, mỗi lần retry là một lần
  gửi thêm. Vì vậy `server_calls` − `requests` = `retries`: `fault=0.05`: 545 − 524 = 21;
  `fault=0.2`: 633 − 504 = 129. Ở `fault=0` hai số bằng nhau (524) vì không có retry, và
  `cache_hits` = 0 vì mỗi (case, tool, args) chỉ được gọi một lần trong một case.
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? CLI không
  ghi fallback nào (`fallback_cases` = 0), nhưng 7 case bị agent hạ cấp: L3A_MOCK_018 (`get_policy`
  lỗi), L3A_MOCK_026 (`get_shipment`), L3A_MOCK_045 (`get_payments`), L3A_MOCK_046 và L3A_MOCK_068
  (`get_order_items`), L3A_MOCK_047 và L3A_MOCK_095 (`get_order`). Cả 7 ra `insufficient_evidence`,
  `needs_investigation`, confidence 0,2, không hoàn tiền, chỉ trích các ref đã nhận. Kết luận không
  bị đoán sai, nhưng mất kết luận đúng: ví dụ L3A_MOCK_018 là đơn huỷ đã trừ tiền, ở lần chạy không
  lỗi được hoàn 433,59 BRL, ở `fault=0.2` khách không được đề xuất hoàn tiền mà phải chờ kiểm tra
  tay. Vì vậy bài nộp dùng lần chạy `final` với server không lỗi.

## 2. Naive so với resilient (`day24 simulate`)

```text
scenario           naive   calls | resilient calls retry dedup llm           detail
-----------------------------------------------------------------------------------
happy_path         OK          4 | OK            4     0     0 -
transient_timeout  CRASH       2 | OK            3     1     0 -             naive: TimeoutError: MCP tool get_payments timed out
server_503_twice   CRASH       1 | OK            4     2     0 -             naive: RuntimeError: MCP tool get_order failed: 503 service unavailable
hung_call          OK          2 | OK            3     1     0 -
full_outage        CRASH       2 | FALLBACK      4     2     0 -             transient -> insufficient_evidence
not_found          CRASH       1 | FALLBACK      1     0     0 -             not_found -> insufficient_evidence
bad_response       CRASH       2 | FALLBACK      2     0     0 -             invalid_response -> insufficient_evidence
duplicate_calls    OK          5 | OK            2     0     3 -
llm_primary_down   CRASH       1 | OK            1     0     0 secondary     naive: LLMError: overloaded
llm_bad_json       CRASH       1 | OK            1     0     0 secondary     naive: ValueError: no JSON object in response
llm_all_down       CRASH       1 | FALLBACK      1     0     0 rule_fallback LLM down -> rule
```

Naive crash ở 8/11 kịch bản; resilient không crash kịch bản nào (7 OK, 4 FALLBACK có kiểm soát).

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó:

- **`server_503_twice` (crash)**: naive crash ngay ở lời gọi thứ nhất (1 call) vì lỗi
  `503 service unavailable` được raise thẳng ra ngoài. Resilient: `classify()` thấy chuỗi
  `unavailable` thuộc `TRANSIENT_MARKERS` nên xếp loại `TRANSIENT`; `_call_with_retry` thử lại với
  exponential backoff + jitter (`RetryPolicy`: tối đa 3 lần, 0,5 s → 1 s); lần thứ 3 thành công.
  Kết quả: OK với 4 call, 2 retry. Đây cũng là cơ chế đã che 21 lỗi ở `fault=0.05` trong thí
  nghiệm thật.
- **`duplicate_calls` (gọi trùng)**: naive gửi 5 lời gọi tới server; resilient chỉ gửi 2, 3 lời gọi
  còn lại được trả từ cache. Cơ chế: `idempotency_key(case_id, tool, args)`; kết quả đã có thì trả
  bản sao (`cache_hits`), lời gọi giống hệt đang chạy thì chờ chung (`inflight_joins`), nên server
  không bị gọi thừa và các agent nhận cùng một `evidence_ref`.

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.

### 3.1 Một case `insufficient_evidence`

**L3A_MOCK_007.** Khách: "I paid for order 17730abf... and never heard back. What happened?"

- Order agent gọi `get_order(order_id=17730abf...)`, nhận `ev_MOCK_z3I6qXqfIFCfYa13OFJYYd-wWxUlUFSu`
  với `data.found = false` (kèm cảnh báo "entity not found in source system"). Handoff
  `ORDER_NOT_FOUND`; coordinator dừng, không giao việc cho payment/shipment/refund vì không có đơn
  nào để kiểm.
- Kết luận: `insufficient_evidence`, `needs_investigation`, confidence 0,2, không hoàn tiền, hành
  động `REQUEST_VALID_ORDER_ID` + `ESCALATE_TO_MANUAL_REVIEW`. Output trích đúng một ref, chính là
  bằng chứng vắng mặt; verifier `PASS`.
- Vì sao không phải `unsupported_claim`: `unsupported_claim` cần **có** evidence và evidence nói ngược
  lời khách (ví dụ shipment cho thấy giao đúng hạn). Ở đây hệ thống không có dữ liệu nào về đơn
  này, nên không thể nói khách sai, chỉ có thể nói chưa đủ bằng chứng. Khách nói "I paid" nhưng
  không có payment nào để đối chiếu, và lời khách không được coi là sự thật.

### 3.2 Một case có `data_conflicts`

**L3A_MOCK_063.** Khách: "My package for order cb363396... came way after the promised date."

- Order agent: `get_order` (`ev_MOCK_PwlXJy2DPsr4k9CPTEId-c5DDoOa6zIk`) cho
  `order_delivered_customer_date = 2018-08-01 20:16:50`, `order_estimated_delivery_date = 2018-07-24`;
  `get_order_items` (`ev_MOCK_nhFyxGNsOCFqNnRyTcFzT7Oa2FvTXC8u`): 1 item, seller `beadbee3...`,
  `shipping_limit_date = 2018-07-18 22:25:06`, `freight_value = 7,79`.
- Payment agent (`PAYMENTS_CONSISTENT`) và refund agent (`NO_REFUND`) không thấy vấn đề, nên
  coordinator xét tới giao hàng.
- Shipment agent: `get_shipment` (`ev_MOCK_vdQUfCCgporz8Rh7Y4ZVYdFl8mRD0NT4`) cho
  `delivered_at = 2018-08-03 00:16:50`: **lệch 2 ngày so với order** (2018-08-01). Đây là xung đột
  nguồn.
- Policy agent: `get_policy("late_delivery")` (`ev_MOCK_zy79gdNgkPTI_qdxIKVyLtNqdbiNJ_Pc`) và
  `get_policy("data_sources")` (`ev_MOCK_EP5ScjwaL8zC6cFUiSewI41wB2c6c9DH`): "Carrier tracking
  (shipment) is authoritative over the order record". Vì vậy chọn ngày của shipment, ghi
  `data_conflicts = [{field: delivered_at, sources: [order.order_delivered_customer_date,
  shipment.delivered_at], selected_source: shipment.delivered_at, resolution_code:
  CARRIER_TRACKING_AUTHORITATIVE}]`.
- Suy luận: trễ theo ngày lịch = 2018-08-03 − 2018-07-24 = 10 ngày (> 0, nên trễ). Bàn giao cho hãng
  `2018-07-31 14:36` sau `shipping_limit_date` `2018-07-18 22:25`, nên lỗi seller.
- Kết luận: `late_delivery_seller`, hoàn `freight_value` 7,79 BRL (refund line theo `order_id`),
  bên chịu trách nhiệm seller `beadbee3...`, confidence 0,85 (thấp hơn mức 0,95 vì có xung đột).
- Nhận xét: ở case này, chọn nguồn nào thì kết luận cũng như nhau (nếu dùng ngày của order thì vẫn
  trễ 8 ngày). Xung đột không đổi kết luận, nhưng vẫn phải ghi lại và áp đúng policy, vì ở một case
  sát mốc, lệch 1–2 ngày có thể biến "đúng hạn" thành "trễ".

### 3.3 Một case bạn làm sai hoặc không chắc

**L3A_MOCK_005.** Khách: "Order 68664ce4...: item out of stock and I was charged anyway."

- Order agent: `get_order` (`ev_MOCK_H1YHHnV4xgoWeAjjIKnsLLIf4_QrF6M2`) cho
  `order_status = unavailable`; `get_order_items` (`ev_MOCK_d3pyEbhIII50uFG430TDQEWfFvx75c8c`) trả
  `items: []`. Payment agent: `get_payments` (`ev_MOCK_JRyTWPxess40r0ILh5sFb2-pyq-oHKnn`) có 1 capture
  245,66 BRL. Policy agent: `get_policy("refund")` (`ev_MOCK_Wy8KsWUPep0F1i25Js_sEHXOsR20mQ-X`):
  "Refund the full amount captured", refund line theo `order_id`.
- Kết luận: `unavailable_order_paid`, hoàn 245,66 BRL, confidence 0,95.
- **Chỗ không chắc**: bên chịu trách nhiệm. Policy không nói ai chịu trách nhiệm cho đơn
  unavailable. Mình chọn `platform` (sàn đã thu tiền một đơn không thể giao), vì `items: []` nên
  không biết seller nào; coach cũng dặn không gọi `get_seller` với id đoán. Có thể đáp án mong đợi
  là `seller` với `party_id = null`. Cùng loại không chắc này áp cho `canceled_order_paid` (chọn
  `platform`) và `payment_mismatch` (chọn `platform`, không phải `payment_provider`).
- Không chắc thứ hai: confidence 0,95 đang phản ánh độ chắc của `primary_issue` (do luật quyết
  định), không phản ánh độ chắc của bên chịu trách nhiệm.
- Sẽ sửa thế nào: hỏi coach (hoặc xem điểm `semantic` của scorer khi có) để biết quy ước bên chịu
  trách nhiệm; nếu cần thì tách độ chắc theo từng claim bằng field `claim_assessments` của schema,
  thay vì một confidence chung.

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Mỗi loại vấn đề có đúng 9–10 case và tín hiệu rất sạch (ví dụ capture trùng luôn cùng `authorization_id` và số tiền, xung đột chỉ lệch 1–2 ngày và không làm đổi kết luận). Chuỗi luật if/elif của mình khớp 100/100 case vì dữ liệu được sinh để khớp luật; với dữ liệu thật có nhiều vấn đề chồng lên nhau (vừa trễ vừa thu thừa) thì quy tắc "luật đầu tiên thắng" sẽ bỏ sót vấn đề thứ hai |
| Lời khiếu nại sinh từ mẫu câu | Regex nhận diện điều khách khẳng định (`late`, `never received`, `charged`...) chỉ đúng vì câu được sinh từ 18 mẫu câu tiếng Anh (đếm sau khi thay id, số tiền, số ngày). Với tin nhắn thật (tiếng Bồ Đào Nha, viết tắt, mơ hồ), nhánh `unsupported_claim` (nhánh duy nhất dựa vào lời khách) sẽ nhận sai và có thể biến một khiếu nại không có cơ sở thành "không luật nào khớp" |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi tiêm độc lập, đều, chỉ dạng 503, nên tỉ lệ lỗi còn lại tính được bằng p³ và retry có tác dụng. Lỗi thật thường đến thành đợt (một dịch vụ sập vài phút): khi đó 3 lần thử trong khoảng 1,5 s đều lỗi, nên con số "retry che hết ở 5%" trong thí nghiệm không suy ra được cho hệ thật. Mỗi điều kiện cũng chỉ chạy 1 lần nên 7 so với 4 case hạ cấp chưa phân biệt được với nhiễu |
| Chấm bằng scorer so với đáp án có sẵn | Điểm đo mức khớp với quy ước của người ra đề (bên chịu trách nhiệm, mã hành động, ref nào là "liên quan"), không đo việc khách có hài lòng hay quyết định có đúng với nhân viên chăm sóc khách hàng không. Các lựa chọn không có trong policy (mục 3.3) có thể bị chấm sai dù hợp lý về nghiệp vụ |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

- **AI**: Claude Code (model Claude Opus 5.5) trong VS Code/Antigravity. Dùng để: đọc đề và lập kế
  hoạch; cài môi trường, tải dữ liệu; viết script khám phá dữ liệu qua MCP (gọi `get_policy` và các
  tool, không đọc file của server); viết `src/student_agent/workflow.py`; viết `ARCHITECTURE.md`;
  tính và soạn dự đoán ở mục 0 (từ công thức p + p² và p³, trước khi chạy); chạy thí nghiệm,
  `simulate`, chạy final, viết hai bài bonus trong `advanced/` (code, test, demo, ảnh chụp), và soạn báo cáo này từ số đo trong `results/runs.csv` và trace. Mình đã
  đọc lại và giải thích được từng phần của `workflow.py`.
- **Tài liệu**: `README.md`, `docs/GUIDE.md`, `docs/mock-server.md`, `docs/resilience.md`,
  `RUBRIC.md`, `RULES.md`, `CHECKPOINTS.md`, `SUBMISSION.md`, schema
  `contracts/schemas/l3a-output-v2.schema.json`, mã nguồn `resilience.py`, `fallback.py`, `cli.py`.
- **Người đã trao đổi**: không có.

## 6. Bonus (nếu làm)

Làm cả hai bài. Code trong `advanced/`, hướng dẫn chạy và bảng tiêu chí trong
[`advanced/README.md`](../../advanced/README.md). Test: `python -m pytest -q advanced/tests`
(17 test pass). Không sửa `solve_case`; demo không ghi vào `outputs/` hay `traces/trace.jsonl`.

### 6.1 MCP Apps: màn hình duyệt case (`advanced/case_review/`)

- Server `case-review` (`python -m advanced.case_review.server`): `review_case` gắn
  `ui://case-review/review.html`, `flag_case` chỉ cho UI (`visibility=["app"]`), `list_cases`,
  `list_flagged`. Chỉ đọc `outputs/` và `traces/`; `case_id` kiểm bằng `CASE_ID_PATTERN` trước khi
  đọc file.
- Test bằng client in-process `async with Client(server)`: metadata UI, MIME
  `text/html;profile=mcp-app`, phát hiện evidence không liên kết, chặn `../secrets`, `flag_case`
  idempotent.
- Demo bằng host cục bộ (`python -m advanced.case_review.devhost`): host đọc resource, nhúng vào iframe
  sandbox và cài phía host của giao thức JSON-RPC qua `postMessage`. Duyệt 3 case (007, 063, 005),
  đánh dấu 063 với `DATA_CONFLICT_CHECK`; bấm lần hai thì server trả "đã có cờ từ trước",
  `review/flags.jsonl` vẫn 1 dòng.

![Duyệt L3A_MOCK_007](../../advanced/screenshots/mcp-apps-1-case007.png)
![Duyệt L3A_MOCK_063, có data conflict](../../advanced/screenshots/mcp-apps-2-case063.png)
![Đánh dấu L3A_MOCK_063 lần hai: idempotent](../../advanced/screenshots/mcp-apps-3b-flag063-again.png)
![Duyệt L3A_MOCK_005](../../advanced/screenshots/mcp-apps-4-case005.png)

### 6.2 AG-UI: timeline điều tra và chat (`advanced/agui/`)

- Server `python -m advanced.agui.server`: `POST /agui` nhận `RunAgentInput`, stream SSE. Bọc
  gateway và trace bằng `ObservingGateway`, `ObservingSource`, `ObservingTrace` để biến lời gọi MCP
  thành `TOOL_CALL_*`, trace thành `STEP_*` và `STATE_DELTA`. Trace demo ghi ra
  `traces/agui-trace.jsonl`.
- Chat trả lời bằng luật chỉ từ output đã lưu theo `threadId` (không LLM, không gọi thêm MCP).
- Test: thứ tự event (`RUN_STARTED` đầu; đúng một `RUN_FINISHED` hoặc `RUN_ERROR` ở cuối; text
  message và tool call đủ bộ, cùng id; step khớp tên), dựng lại state từ snapshot + delta ra
  `status="done"` với đủ 5 loại event bắt buộc, câu hỏi tiếp trong cùng thread, solver lỗi thành
  `RUN_ERROR`, retry vẫn hoàn tất, đóng stream giữa chừng không treo.
- Demo với `day24 mock-server --fault-rate 0.05`: điều tra lặp L3A_MOCK_063, ở lần thứ 6
  `get_policy` bị lỗi 503, UI hiện "retry ×1 rồi thành công" và điều tra vẫn kết thúc `PASS`; sau đó
  hỏi "Hoàn bao nhiêu?", "Ai chịu trách nhiệm?", "Có xung đột dữ liệu không, bằng chứng nào?".

![Timeline AG-UI, tool call bị retry vẫn hoàn tất](../../advanced/screenshots/agui-1-timeline-retry.png)
![Chat hỏi tiếp trong cùng thread](../../advanced/screenshots/agui-2-chat.png)

Ảnh được chụp tự động bằng Chrome headless qua DevTools Protocol (`advanced/demo/cdp.mjs`); thao
tác bấm Flag và gửi câu hỏi là thao tác thật trên UI, không phải ảnh dựng.
