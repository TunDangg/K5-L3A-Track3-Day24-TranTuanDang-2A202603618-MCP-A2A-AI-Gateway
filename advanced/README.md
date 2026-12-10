# Bài nâng cao · Day 24 · Track 3

Hai bài bonus, không sửa `solve_case` hay bất kỳ file nào bị khoá. Cài thêm phụ thuộc:

```sh
pip install -e ".[dev,advanced]"
python -m pytest -q advanced/tests          # 17 test, cả hai bài
```

| Thư mục | Nội dung |
|---|---|
| `case_review/` | Bài 1, MCP Apps: server `case-review`, UI `review.html`, dev host |
| `agui/` | Bài 2, AG-UI: agent bọc `solve_case`, server SSE, frontend hai khung |
| `tests/` | `test_case_review.py` (client in-process), `test_agui.py` (thứ tự event, state, chat, lỗi) |
| `demo/` | `cdp.mjs`: điều khiển Chrome headless qua DevTools Protocol (Node ≥ 22, không cần thư viện) để chụp ảnh demo |
| `screenshots/` | Ảnh demo của cả hai bài |

## Bài 1 · MCP Apps: màn hình duyệt case

```sh
python -m advanced.case_review.server --port 8002    # MCP server cho host MCP Apps thật: http://127.0.0.1:8002/mcp
python -m advanced.case_review.devhost               # host demo cục bộ: http://127.0.0.1:8003
```

- `review_case(case_id)` gắn `_meta.ui.resourceUri = ui://case-review/review.html`; trả
  `structuredContent` (assessment, refund + `refund_lines`, `responsible_parties`, `data_conflicts`,
  timeline trace, evidence kèm agent đã consume hoặc "không liên kết") và `content` dạng text cho
  host không hỗ trợ Apps.
- `flag_case(case_id, reason_code)` có `_meta.ui.visibility = ["app"]`, ghi `review/flags.jsonl`,
  idempotent theo `(case_id, reason_code)`, không sửa `outputs/`.
- `list_cases()`, `list_flagged()` cho model.
- Server chỉ đọc `outputs/` và `traces/trace.jsonl`; không gọi Evidence Gateway, không tạo `ev_...`.
  `case_id` được kiểm bằng `CASE_ID_PATTERN` trước khi đọc file; `reason_code` theo
  `^[A-Z][A-Z0-9_]{2,79}$`.
- `review.html` tự chứa, không tải script ngoài, chỉ nhận message có `event.source === window.parent`,
  render bằng `textContent`. Giao thức: `ui/initialize` → `ui/notifications/initialized` → nhận
  `tool-input` / `tool-result` → `tools/call` (`flag_case`) → `ui/notifications/size-changed`.
- `devhost.py` + `host.html` đóng vai host: đọc resource qua `resources/read`, nhúng vào iframe
  `sandbox="allow-scripts"`, trả lời `ui/initialize`, đẩy `tool-input` / `tool-result`, chỉ chuyển
  tiếp `tools/call` cho tool có `visibility` chứa `app`, và ghi log mọi message JSON-RPC. Có thể dùng
  host khác (ví dụ `examples/basic-host` của ext-apps) với server ở cổng 8002.

Demo (`screenshots/mcp-apps-*.png`): duyệt `L3A_MOCK_007` (insufficient_evidence), `L3A_MOCK_063`
(có data conflict), `L3A_MOCK_005`; đánh dấu `L3A_MOCK_063` với `DATA_CONFLICT_CHECK`, bấm lần hai
thì server trả "đã có cờ từ trước", `review/flags.jsonl` vẫn 1 dòng.

```sh
node advanced/demo/cdp.mjs advanced/demo/mcp_apps_demo.json   # khi devhost đang chạy
```

| Tiêu chí | Ở đâu |
|---|---|
| `review_case` có `resourceUri`, `flag_case` có `visibility=["app"]` | `test_tools_declare_ui_metadata` |
| `read_resource` trả HTML với MIME `text/html;profile=mcp-app` | `test_ui_resource_is_mcp_app_html` |
| Phát hiện evidence ref không có `tool_result_consumed` | `test_review_case_detects_unlinked_evidence` |
| `../secrets` bị từ chối | `test_path_traversal_is_rejected` (6 biến thể) |
| `flag_case` idempotent, không chạm `outputs/` | `test_flag_case_is_idempotent_and_never_touches_outputs` |
| Client in-process `async with Client(server)` | toàn bộ `test_case_review.py` |
| Demo: duyệt 3 case, đánh dấu 1 case | `screenshots/mcp-apps-1..4*.png` |

### Câu hỏi thảo luận

1. **Vì sao tách server duyệt khỏi Evidence Gateway?** Hai server có quyền khác nhau. Gateway là
   nguồn sự thật, cấp `evidence_ref` và ghi audit theo key của agent; server duyệt chỉ đọc kết quả và
   ghi cờ. Nếu gộp, UI của người duyệt sẽ có đường gọi tool dữ liệu khách hàng và audit sẽ lẫn lời
   gọi của người với của agent, làm hỏng provenance. Tách ra cũng cho phép tắt hoặc thay UI mà không
   đụng tới nguồn dữ liệu.
2. **Khi nào cần người duyệt trước khi hoàn tiền?** Khi confidence thấp (< 0,9 trong hệ này, ví dụ
   0,85 ở case có xung đột), khi số tiền lớn (ví dụ trên 500 BRL như L3A_MOCK_010: 1528,99 BRL), khi
   có `data_conflicts`, khi verifier hạ cấp (`DEGRADED_*` / `DOWNGRADED_*`), hoặc khi có evidence
   không liên kết với trace. Hoàn tiền là hành động khó đảo ngược, nên nhóm rủi ro cao đi qua người.
3. **Dữ liệu nào không được đi qua `postMessage`?** API key và token (`MCP_API_KEY`, key LLM),
   nội dung `.env`, prompt và chain-of-thought, dữ liệu cá nhân thô của khách (địa chỉ, thông tin thẻ)
   và toàn bộ payload evidence. UI chỉ nhận phần tóm tắt cần để duyệt; `attributes` của trace cũng bị
   lược bỏ. `postMessage` dùng `"*"` vì iframe sandbox có origin `null`, nên chỉ gửi dữ liệu mà
   mọi trang nhúng đều được phép thấy.

## Bài 2 · AG-UI: tiến trình agent theo thời gian thực

```sh
day24 mock-server --fault-rate 0.05     # terminal 1
python -m advanced.agui.server          # terminal 2: http://127.0.0.1:8004
```

- `POST /agui` nhận `RunAgentInput`, trả SSE (`ag_ui.encoder.EventEncoder`).
- Có `forwardedProps.case_id` (hoặc một case id trong tin nhắn) thì chạy điều tra bằng chính
  `solve_case`, không sửa hàm:
  - `ObservingGateway` bọc `ResilientGateway`: mỗi lời gọi MCP thành `TOOL_CALL_START` → `ARGS` →
    `END` → `RESULT`; `RESULT` chỉ mang `{evidence_ref, domain, found, attempts, retries}`.
  - `ObservingSource` nằm giữa `ResilientGateway` và MCP client, nên thấy từng lần gửi tới server:
    lần lỗi thành `CUSTOM mcp_attempt_failed`, nhờ đó UI hiện được retry.
  - `ObservingTrace` ghi trace ra `traces/agui-trace.jsonl` (không trộn với trace nộp bài) và đẩy
    `STATE_DELTA add /timeline/-`; `task_assigned` / `handoff` thành `STEP_STARTED` / `STEP_FINISHED`.
  - Cuối: `STATE_DELTA replace /output` + `/status = done`, một tin nhắn tóm tắt, `RUN_FINISHED`.
- Không có case id thì là câu hỏi chat: trả lời bằng luật **chỉ từ output đã lưu cho `threadId`
  đó** (hoàn bao nhiêu, ai chịu trách nhiệm, bằng chứng, xung đột, kết luận). Không dùng LLM, không
  gọi thêm MCP.
- Lỗi bất kỳ của solver (kể cả `NotImplementedError`) thành `RUN_ERROR` và stream dừng ngay.
  `GatewayError` được xử lý như CLI (output `insufficient_evidence`).
- Trình duyệt đóng tab: Starlette đóng generator, khối `finally` huỷ task điều tra.
- Frontend `index.html` tự parse SSE từ `fetch` (`ReadableStream`) và tự áp JSON Patch.

Demo (`screenshots/agui-*.png`): mock server `--fault-rate 0.05`, điều tra lặp `L3A_MOCK_063`; ở
lần thứ 6 `get_policy` bị 503, UI hiện "retry ×1 rồi thành công", điều tra vẫn kết thúc `PASS`;
sau đó hỏi 3 câu trong cùng thread.

```sh
node advanced/demo/cdp.mjs advanced/demo/agui_demo.json      # khi 2 server trên đang chạy
```

| Tiêu chí | Ở đâu |
|---|---|
| Một lần điều tra tuân thủ mọi quy tắc thứ tự | `test_investigation_follows_every_ordering_rule` |
| Snapshot + mọi delta → `status="done"`, `output.case_id` đúng, đủ 5 loại event | `test_snapshot_plus_deltas_rebuild_the_final_state` |
| Câu hỏi tiếp trong cùng `threadId` trả lời từ output | `test_follow_up_in_same_thread_is_answered_from_the_output` |
| Solver ném lỗi → `RUN_ERROR` | `test_solver_error_ends_with_run_error` |
| Retry vẫn hoàn tất | `test_retried_tool_calls_still_complete` + `screenshots/agui-1-timeline-retry.png` |
| Đóng stream giữa chừng không treo | `test_closing_the_stream_cancels_the_investigation` |

### Câu hỏi thảo luận

1. **Vì sao `TOOL_CALL_RESULT` chỉ mang tóm tắt?** Frontend là vùng kém tin cậy nhất: dữ liệu ra tới
   trình duyệt có thể bị lưu, chụp, gửi lại. Người dùng chỉ cần biết bước nào đã có bằng chứng
   (`evidence_ref`, `domain`, `found`), không cần thanh toán hay địa chỉ của khách. Tóm tắt cũng giữ
   stream nhỏ, và `evidence_ref` vẫn tra ngược được về audit khi cần.
2. **`STATE_SNAPSHOT` so với `STATE_DELTA`?** Delta rẻ và giữ thứ tự, nhưng chỉ đúng khi client đã có
   đúng trạng thái trước đó. Gửi lại snapshot khi bắt đầu một run (như ở đây), khi client kết nối
   lại hoặc mất event, khi phát hiện lệch (patch lỗi, `test` op thất bại), hoặc khi số delta đã lớn
   hơn kích thước state.
3. **Người dùng đóng tab giữa chừng?** Huỷ lần điều tra để không tốn lời gọi MCP vô ích (đã làm:
   `finally` gọi `task.cancel()`), giữ trace đã ghi để kiểm toán, và không ghi kết quả dở dang vào
   output. Nếu muốn cho phép xem lại, có thể để chạy nốt và lưu theo `threadId` / `runId` để client
   kết nối lại nhận snapshot.
