# Architecture Record · Day 24 · Track 3

Thiết kế của `solve_case` trong `src/student_agent/workflow.py`. Mọi quyết định ở đây kiểm chứng
được bằng `outputs/`, `traces/trace.jsonl` và `results/runs.csv`.

## 1. System overview

```text
inputs/<case_id>.json
      │  (CLI ghi case_received)
      ▼
 Coordinator ──task_assigned──► Order agent ──┐
      │                         Payment agent ├── ResilientGateway ── MCP Evidence Gateway
      │                         Refund agent  │   (idempotency, retry,      (9 tool get_*,
      │                         Shipment agent│    timeout, try_call)        audit log)
      │                         Policy agent ─┘
      │◄──────handoff + decision_code──────┘
      ▼
 Coordinator: chuỗi luật if/elif → bản nháp output
      ▼
 Verifier (không gọi tool) ── PASS / DEGRADED_* / DOWNGRADED_*
      ▼
 outputs/<case_id>.json  +  trace (CLI ghi case_finalized)  →  day24 package → submission.zip
```

Các case chạy tuần tự (CLI lặp 100 case); trong một case các agent cũng chạy tuần tự để trace có
thứ tự rõ ràng. Hệ thống dùng luật xác định, không dùng LLM: 5 policy đã mô tả đủ luật, phần còn lại
là so sánh số tiền và ngày.

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| Coordinator | `case` (input), handoff của các agent | Lấy `order_id` từ `referenced_order_ids`, giao việc, chọn `primary_issue` theo chuỗi luật có thứ tự, ghép output. Không gọi tool | `task_assigned` cho từng agent; bản nháp output cho verifier |
| Order/item | `order_id` | `get_order`, `get_order_items`. Phát hiện đơn không tồn tại (`found=false`) | `ORDER_FOUND` / `ORDER_NOT_FOUND` / `SOURCE_UNAVAILABLE` / `ITEMS_UNAVAILABLE` |
| Payment | `order_id`, items đã có | `get_payments`. So tổng capture với Σ(price + freight), tìm capture trùng `authorization_id` + số tiền | `DUPLICATE_CAPTURE` / `OVERCHARGE` / `VALID_SPLIT` / `PAYMENTS_CONSISTENT` |
| Refund | `order_id`, `received_at` | `get_refunds`. Phân loại refund lỗi, đang xử lý trong hạn hay quá hạn | `REFUND_FAILED` / `REFUND_PENDING_WITHIN_SLA` / `REFUND_PENDING_OVERDUE` / `NO_REFUND` |
| Shipment | `order_id`, order và items đã có | `get_shipment` (chỉ khi đơn không ở trạng thái canceled/unavailable). Tính trễ theo ngày lịch, trách nhiệm theo thời điểm bàn giao, phát hiện xung đột order ↔ shipment | `ON_TIME` / `LATE_SELLER_HANDOVER` / `LATE_CARRIER` / `NOT_DELIVERED` / `NO_SHIPMENT` |
| Policy | danh sách topic coordinator cần | `get_policy(topic)` cho đúng luật đã áp, thêm `data_sources` khi có xung đột; ghi `policy_decided` | `POLICY_FOUND` / `SOURCE_UNAVAILABLE` |
| Verifier | bản nháp output, tập evidence đã nhận | Kiểm invariant (mục 6). Không gọi tool | `verification_completed`: `PASS`, `DEGRADED_<lý do>` hoặc `DOWNGRADED_<invariant>` |

Quyền gọi tool: mỗi agent chỉ gọi tool của miền mình (bảng trên). `get_seller`, `get_customer`,
`get_product` không được dùng: không luật nào trong policy cần chúng, và đơn `unavailable` có
`items: []` nên không có `seller_id` để hỏi (không gọi với id đoán).

## 3. Giao tiếp giữa các agent

- **Envelope**: mỗi agent là một hàm async nhận `CaseContext` và tham số (`order_id`,
  `received_at`, danh sách topic), trả về một dict tóm tắt có `ok` và `code` (decision code) cùng
  các số đã tính (ví dụ `captured`, `expected`, `duplicates`, `late_days`, `conflicts`). Coordinator
  chỉ đọc dict này và evidence trong `ctx.received`.
- **Correlation**: `CaseContext` được tạo mới cho mỗi case, giữ `case_id`, evidence đã nhận và tool
  bị lỗi. Mọi lời gọi MCP truyền `case_id` của case đó; CLI gọi `gateway.forget_case` sau mỗi case,
  nên evidence không thể dùng lại giữa các case.
- **Điều kiện handoff**: mỗi agent luôn kết thúc bằng đúng một `handoff` về coordinator, kể cả khi
  nguồn lỗi (`SOURCE_UNAVAILABLE`). Order agent trả `ORDER_NOT_FOUND` thì coordinator dừng, không
  giao việc cho agent khác. Shipment agent chỉ được giao khi đơn đã có thể được gửi đi.
- **Timeout và vòng lặp**: không có vòng lặp giữa các agent; luồng là một đường thẳng order →
  payment → refund → (shipment) → policy → verifier, mỗi agent được giao việc tối đa một lần. Timeout
  60 s mỗi lời gọi và retry nằm ở `ResilientGateway`, agent không tự retry.
- **Trace**: chỉ ghi sự kiện quan sát được (`task_assigned`, `tool_result_consumed`, `handoff`,
  `policy_decided`, `verification_completed`) với decision code; không ghi lời khách, prompt hay
  nội dung suy luận.

## 4. Evidence lifecycle

1. **Nhận**: `CaseContext.fetch()` gọi `gateway.try_call(tool, case_id=..., ...)`. Response đã được
   `EvidenceGateway` kiểm theo schema `mcp-evidence-response-v1` trước khi tới agent.
2. **Lưu**: evidence hợp lệ được lưu vào `ctx.received` theo tên tool (policy theo
   `get_policy:<topic>`), cùng `evidence_ref` do server cấp. Ref không bao giờ được tạo hay sửa.
3. **Consume**: ngay khi nhận, agent emit `tool_result_consumed` với `tool_name` và ref đó, nên mọi
   ref có thể xuất hiện trong output đều đã có trong trace.
4. **Vắng mặt**: `data.found == false` là bằng chứng của sự vắng mặt (đơn không tồn tại): được
   trích dẫn khi kết luận `insufficient_evidence`. Evidence có dữ liệu không có key `found`.
5. **Map vào output**: mỗi nhánh kết luận khai báo danh sách evidence nó dựa vào, và chỉ những ref
   đó vào `evidence_refs`, ví dụ `duplicate_charge` = order + payments + policy `payments`;
   `late_delivery_*` = order + items + shipment + policy `late_delivery` (+ `data_sources` khi có
   xung đột). Evidence đã đọc nhưng không ủng hộ kết luận (ví dụ refunds rỗng) không được trích.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`) | Agent dùng `try_call`: hết lần retry thì coordinator hạ cấp case thành `insufficient_evidence` / `needs_investigation`, confidence 0,2, không hoàn tiền, chỉ trích ref đã nhận | `verification_completed`, `DEGRADED_TOOL_TRANSIENT` (+ `failed_tools` trong attributes) |
| Not found | Không: cache âm theo idempotency key | Server trả evidence `found=false` (không phải lỗi): đơn không tồn tại → `insufficient_evidence` trích ref vắng mặt | `handoff` `ORDER_NOT_FOUND`, `verification_completed` `PASS` |
| Response sai evidence contract | Không | Không dùng dữ liệu đó; case hạ cấp như dòng trên (hoặc fallback của CLI) | `DEGRADED_*` / `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Không áp dụng: hệ không dùng LLM | Luật xác định (regex chỉ để nhận diện điều khách khẳng định) | Không có |
| Source conflict | Không | Gọi `get_policy("data_sources")`: shipment (tracking hãng vận chuyển) thắng order. Tính trễ bằng ngày của shipment, ghi `data_conflicts` (`field`, `sources`, `selected_source`, `resolution_code=CARRIER_TRACKING_AUTHORITATIVE`), confidence giảm từ 0,95 xuống 0,85 | `policy_decided` `POLICY_DATA_SOURCES` |
| Invalid specialist result | Không | Verifier phát hiện vi phạm invariant (mục 6) thì thay bản nháp bằng output `insufficient_evidence`; không sửa số cho khớp. Không luật nào khớp, hoặc refund pending đã quá hạn (policy không mô tả) cũng hạ cấp | `DOWNGRADED_<invariant>` / `DEGRADED_NO_RULE_MATCHED` / `DEGRADED_REFUND_PENDING_PAST_SLA` |

Chuỗi lỗi của server khi tiêm lỗi là `503 service unavailable, try again`; `TRANSIENT_MARKERS` có
sẵn `unavailable` nên không cần sửa `resilience.py`.

Kiểm thử offline: `day24 simulate` và `pytest` (xem `docs/resilience.md`). Nhánh hạ cấp được thử với
một gateway giả luôn trả 503 cho `get_shipment`: 3 lần gọi server (2 retry), output
`insufficient_evidence`, trace `DEGRADED_TOOL_TRANSIENT`.

Retry có giới hạn và idempotent. Missing evidence không bao giờ được chuyển thành dữ liệu phỏng đoán.

## 6. Verification invariants

Verifier chạy cho mọi case, kể cả case hạ cấp:

1. **Schema**: output đúng khung `l3a-output-v2` (CLI kiểm lại bằng JSON Schema trước khi ghi).
2. **Entity scope**: `case_id` của output trùng case; `order_ids` chứa đúng `order_id` của evidence
   `get_order`.
3. **Evidence ownership**: mọi `evidence_refs` nằm trong tập ref nhận được **trong case này**; output
   có ít nhất một ref.
4. **Claim linkage**: mọi ref được trích đều đã có `tool_result_consumed` (bảo đảm bởi `fetch`).
5. **Money totals**: Σ `refund_lines.amount_brl` = `recommended_refund_brl` (2 chữ số); không có
   dòng hoàn tiền ≤ 0.
6. **Status / action consistency**: `no_action` thì không hoàn tiền; `action_required` thì có ít nhất
   một `resolution_actions`.
7. **Confidence bounds**: confidence trong [0, 1]; `insufficient_evidence` có confidence ≤ 0,3 và
   không hoàn tiền.

Vi phạm bất kỳ invariant nào: hạ cấp, ghi `DOWNGRADED_<invariant đầu tiên>`.

Luật nghiệp vụ coordinator áp (theo thứ tự, luật đầu tiên khớp thắng): refund failed → refund
pending trong hạn → đơn canceled/unavailable đã trừ tiền → capture trùng → thu thừa → trả nhiều phần
hợp lệ → giao trễ (seller nếu `handed_to_carrier_at` sau `shipping_limit_date` muộn nhất, tính cả
giờ; ngược lại logistics) → khách khẳng định trễ/chưa nhận nhưng giao đúng hạn (`unsupported_claim`).
Refund đứng trước canceled vì các đơn có refund cũng ở trạng thái canceled; capture trùng đứng trước
thu thừa vì capture trùng cũng làm tổng vượt tiền hàng.

## 7. Reproducibility

- Python 3.11, `pip install -e ".[dev]"`; dependency theo khoảng phiên bản trong `pyproject.toml`
  (`mcp>=2,<3`, `httpx2>=2,<3`, `jsonschema>=4.25,<5`).
- Không dùng LLM (`LLM_PROVIDER` rỗng), không có seed: workflow xác định. Nguồn ngẫu nhiên duy nhất
  là lỗi tiêm của server (`--fault-rate`) và jitter của retry.
- Concurrency: 1 (case tuần tự, lời gọi tuần tự trong case); khoảng 5 lời gọi MCP mỗi case,
  524 lời gọi cho 100 case khi không lỗi.
- Lệnh:

  ```sh
  day24 mock-server [--fault-rate F]      # terminal riêng
  day24 run --note "<điều kiện>"
  day24 validate && day24 package && day24 verify --mssv <MSSV>
  ```

- `MCP_API_KEY` nằm trong `.env` (không commit).
