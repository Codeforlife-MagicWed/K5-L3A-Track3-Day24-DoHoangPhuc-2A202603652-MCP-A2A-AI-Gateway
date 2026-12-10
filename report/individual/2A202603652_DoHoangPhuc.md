# Báo cáo Day 24 · Track 3 · Đỗ Hoàng Phúc · 2A202603652

Fork: https://github.com/Codeforlife-MagicWed/K5-L3A-Track3-Day24-DoHoangPhuc-2A202603652-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: `0c62623`

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | `0` | `0` | Server không tiêm lỗi 503 nên mọi lời gọi MCP (~366 requests cho 100 case) đều thành công ngay lần thử đầu tiên. |
| `fault=0.05` | `15–25` | `0` | Với 366 requests và tỉ lệ lỗi 5%, số lỗi tạm thời kỳ vọng là ~19 lần. Do `ResilientGateway` retry tối đa `max_attempts=3`, xác suất 1 lời gọi trượt cả 3 lần chỉ là `0.05^3 = 0.000125` (~0.05 case trên 366 lời gọi), nên retry gần như che hết lỗi. |
| `fault=0.2` | `80–110` | `2–5` | Với tỉ lệ lỗi 20%, số lần thử lại tăng mạnh (~366 × 0.2 / 0.8 ≈ 91 lần). Xác suất 1 lời gọi trượt cả 3 lần là `0.2^3 = 0.008`, trên ~366 lời gọi kỳ vọng khoảng 2–4 lời gọi hết retry và làm các case tương ứng rơi về fallback `insufficient_evidence`. |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

Cả 3 mốc đo thực tế (`fault=0`: 0 retry / 0 fallback; `fault=0.05`: 24 retry / 0 fallback; `fault=0.2`: 106 retry / 5 fallback) đều nằm trong khoảng dự đoán. Điểm thú vị thực tế mà ban đầu chưa ước lượng kỹ là ở điều kiện `fault=0.2`, tổng `requests` giảm từ `366` (ở `fault=0`) xuống còn `357` (-9 requests) vì 5 case bị fallback dừng sớm ngay khi một lời gọi đầu bị hết retry, không thực hiện các lời gọi tool phía sau nữa.

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `workflow_sha`, `requests`, `server_calls`, `retries`, `failures`, `fallback_cases`):

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `04a7172fc1ed` | 366 | 366 | 0 | 0 | 0 |
| `fault=0.05` | `04a7172fc1ed` | 366 | 390 | 24 | 0 | 0 |
| `fault=0.2` | `04a7172fc1ed` | 357 | 463 | 106 | 5 | 5 |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- **Retry che được lỗi tới mức `fault` nào?** Ở điều kiện `fault=0.05`, `ResilientGateway` thực hiện `24` lần `retries` và che được toàn bộ lỗi (`failures=0`, `fallback_cases=0`, giống điều kiện `fault=0`). Khi tăng lên điều kiện `fault=0.2`, dù thực hiện `106` lần `retries`, vẫn có `5` lời gọi trượt cả 3 lần thử (`max_attempts=3`), khiến `failures=5` và `fallback_cases=5`.
- **Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu?** Mỗi lần retry gửi thêm 1 request vật lý lên server cho cùng 1 `request` logic nên `server_calls = requests + retries`. Cụ thể: ở điều kiện `fault=0`, `server_calls` bằng `requests` (`366` so với `366`, chênh `0`); ở điều kiện `fault=0.05`, `server_calls = 390` lớn hơn `requests = 366` đúng `24` lời gọi (`+6.56%`, bằng đúng `retries=24`); ở điều kiện `fault=0.2`, `server_calls = 463` lớn hơn `requests = 357` đúng `106` lời gọi (`+29.69%`, bằng đúng `retries=106`).
- **Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case?** Ở điều kiện `fault=0.2`, 5 case bị fallback là `L3A_MOCK_002`, `L3A_MOCK_015`, `L3A_MOCK_019`, `L3A_MOCK_051` và `L3A_MOCK_059`. Khi hết retry, `ResilientGateway` raise `GatewayError(transient)` và CLI chuyển các case này sang `insufficient_evidence` / `needs_investigation` (`confidence=0.2`, hoàn `0 BRL`) để không làm dừng 95 case còn lại; tuy nhiên kết luận nghiệp vụ thật của các case cần hoàn tiền (như `L3A_MOCK_002`, `L3A_MOCK_015`) bị mất và có thể bị 0 điểm nếu nộp nhầm bản chạy có lỗi. Vì vậy lần chạy nộp bài cuối cùng (`note: final`) đã được chạy lại ở điều kiện `fault=0` (`fallback_cases=0`).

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

- **Một kịch bản naive crash / gọi trùng và cơ chế sửa trong `resilience.py`:**
  - Ở kịch bản `server_503_twice`, hệ `naive` bị **CRASH** ngay ở lần gọi thứ `1` (`RuntimeError: 503 service unavailable`), trong khi hệ `resilient` hoàn thành **OK** với `4` lần gọi và `2` lần `retry` nhờ cơ chế nhận diện lỗi tạm thời (`TRANSIENT_MARKERS`) kết hợp vòng lặp thử lại có exponential backoff + jitter (`RetryPolicy`, `max_attempts=3`) trong `ResilientGateway`.
  - Ở kịch bản `duplicate_calls`, hệ `naive` gọi server `5` lần, còn hệ `resilient` giảm xuống còn `2` lần gọi (`dedup=3`) nhờ `idempotency_key(case_id, tool, args)` (SHA-256) kết hợp cache theo case và gộp lời gọi song song (`inflight_joins`).

## 3. Phân tích 3 case

### 3.1 Một case `insufficient_evidence`: `L3A_MOCK_007`
- **Lời khách:** *"I paid for order 17730abfa8d9d28e57620c6e99043790 and never heard back. What happened?"*
- **Luồng agent & tool:** `coordinator` giao `order-agent` gọi `get_order(case_id="L3A_MOCK_007", order_id="17730abfa8d9d28e57620c6e99043790")`. Server trả `data.found = false` kèm `evidence_ref = ev_MOCK_JxyFRU527PMvClHn2130TqGsp9pefYeo`. `order-agent` ghi `tool_result_consumed`, bàn giao `ORDER_NOT_FOUND`, và không gọi thừa các tool khác.
- **Kết luận & confidence:** `primary_issue = insufficient_evidence`, `case_status = needs_investigation`, `confidence = 0.25`, hoàn `0.0 BRL`, hành động `REQUEST_VALID_ORDER_ID`. Vì `found=false` là **bằng chứng của sự vắng mặt** (khác với `unsupported_claim` khi có dữ liệu bác bỏ lời khách), hệ trích dẫn chính `evidence_ref` này và giữ độ tin cậy thấp.

### 3.2 Một case có `data_conflicts`: `L3A_MOCK_021`
- **Lời khách:** *"Order be8e82214fcaada34c6b645f54e20737 arrived 22 days late. I want compensation."*
- **Luồng agent & tool:**
  - `order-agent` gọi `get_order` (`ev_MOCK_TvxIbC8WSe_QDfEe4TSvNDrXhSV8LJou`).
  - `shipment-agent` gọi `get_shipment` (`ev_MOCK_l48hCS0-CklaCdOwbVQyEwrDhPae9JBE`) và phát hiện ngày giao `order_delivered_customer_date` ở `order` khác với `delivered_at` ở `shipment`.
  - `policy-agent` gọi `get_policy(topic="data_sources")` (`ev_MOCK_l5V2xLCzpkPxpx_WOUGtuC5cSXvh6Ta9`) xác nhận nguồn `shipment` được ưu tiên hơn `order` → ghi `data_conflicts` (`field="delivered_at"`, `sources=["order", "shipment"]`, `selected_source="shipment"`, `resolution_code="PREFER_CARRIER_TRACKING"`).
  - `policy-agent` gọi `get_policy(topic="late_delivery")` (`ev_MOCK_qjBk9ioQQD-oYcd9nlX7zifILiQU0XG3`); `order-agent` gọi `get_order_items` (`ev_MOCK_6pnzbCkpQhOrNwl4Er3k5o3xfdZspHq5`) lấy `freight_value = 14.1` BRL và `shipping_limit_date`.
- **Kết luận & confidence:** Vì người bán bàn giao đúng hạn nhưng hãng vận chuyển `carrier_loggi` giao sau ngày hẹn theo ngày lịch, hệ kết luận `primary_issue = late_delivery_logistics`, `case_status = action_required`, `confidence = 0.95`, hoàn `14.1 BRL` (`LATE_DELIVERY_FREIGHT_REFUND`), bên chịu trách nhiệm `logistics_provider` (`carrier_loggi`).

### 3.3 Một case làm sai ở vòng đầu và đã sửa: `L3A_MOCK_045`
- **Lời khách:** *"I never received order 710f37eedfb2fb87e94a613ba119a086. Refund me now."*
- **Lỗi ở phiên bản `dev-v1`:** Trong lần chạy `dev-v1` (`379` requests), hàm `_classify_complaint_hint` chưa có từ khóa `"never received"` ở nhánh `shipment`, nên case này (cùng 3 case tương tự `L3A_MOCK_073`, `089`, `095`) rơi vào nhánh `payment` và gọi `get_order_items` + `get_payments` thay vì `get_shipment`. Dù vẫn ra `unsupported_claim`, bằng chứng trích dẫn lại sai miền (dùng `payment` thay vì `shipment` chứng minh đơn đã được giao đúng hạn).
- **Cách sửa ở phiên bản `dev-v2` / `final`:** Bổ sung nhóm từ khóa `"never received"`, `"not received"`, `"didn't receive"` vào nhánh `shipment`, đồng thời chỉ gọi `get_order_items` khi xác nhận giao trễ. Nhờ đó ở lần chạy `final` (`366` requests, giảm `13` requests so với `dev-v1`), `L3A_MOCK_045` gọi đúng `get_order` (`ev_MOCK_pPz3HXjm2bp4OrRLawhRcIG48BjPBhQG`), `get_shipment` (`ev_MOCK_Loi-2g5rWonXZRWXsiELiBO7qVyRcm3g`, `shp_9c2be591a9b5e0ad`) và `get_policy(topic="late_delivery")` (`ev_MOCK_m_cGJc57jIcPv2YOtXRrCnMr2rUoLEwz`), kết luận `unsupported_claim`, `no_action`, `confidence = 0.95`, hoàn `0.0 BRL`.

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, một hệ quả cụ thể cho kết luận:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Các kịch bản refund, trừ trùng, thu thừa và xung đột nguồn được thiết kế sạch và tách bạch hơn dữ liệu thực tế; không thể suy rộng rằng bộ luật hiện tại xử lý đủ các tình huống phức tạp ngoài thực tế (như hoàn tiền một phần nhiều lần hay chargeback ngân hàng). |
| Lời khiếu nại sinh từ mẫu câu | Bộ phân loại từ khóa (`_classify_complaint_hint`) đạt độ chính xác cao trên 100 case tiếng Anh có cấu trúc sẵn, nhưng sẽ dễ định tuyến sai nếu gặp tin nhắn thật đa ngôn ngữ, viết tắt, sai chính tả hoặc gộp nhiều khiếu nại trong cùng một câu. |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi 503 tiêm độc lập (i.i.d.) giúp `RetryPolicy` che hết lỗi ở `fault=0.05` (`0` fallback), nhưng ngoài thực tế lỗi mạng thường xảy ra theo chùm (correlated outage kéo dài vài phút) nên retry ngắn 3 lần sẽ không đủ và cần circuit breaker hoặc hàng đợi xử lý lại (dead-letter queue). |
| Chấm bằng scorer so với đáp án có sẵn | Điểm cao trên scorer chứng minh hệ tuân thủ schema, provenance và luật nghiệp vụ của bộ benchmark, nhưng chưa đánh giá được mức độ hài lòng của khách hàng thật hay chất lượng giao tiếp của nhân viên chăm sóc khách hàng. |

## 5. Ghi nhận hỗ trợ

- **AI đã dùng:** Sử dụng trợ lý lập trình Antigravity để giải thích yêu cầu đề bài, rà soát cấu trúc schema/MCP, hỗ trợ viết và tinh chỉnh code `src/student_agent/workflow.py`, chạy kiểm thử thí nghiệm độ bền và rà soát tài liệu báo cáo/`ARCHITECTURE.md`. Mọi dòng code trong `workflow.py` và số liệu trong báo cáo đều đã được kiểm chứng lại qua `day24 run`, `day24 validate`, `pytest` và `day24 verify`.
- **Tài liệu đã đọc:** `README.md`, `docs/GUIDE.md`, `docs/mock-server.md`, `docs/resilience.md`, `RUBRIC.md`, `RULES.md`, `CHECKPOINTS.md`, `SUBMISSION.md`, `contracts/schemas/l3a-output-v2.schema.json`, `contracts/scoring/scoring-policy-v2.json`.
- **Người đã trao đổi:** Không có.

## 6. Bonus (nếu làm)

Đã hoàn thành cả **2 bài tập nâng cao** trong thư mục `advanced/` (xem hướng dẫn chi tiết cách chạy tại [`advanced/README.md`](../../advanced/README.md)).

### 6.1 Bonus 1 · MCP Apps (`advanced/mcp_apps/`, +5đ)
- **Triển khai:** MCP server `case-review` dùng `mcp.server.apps.Apps` (`advanced/mcp_apps/server.py`), chỉ đọc `outputs/` và `traces/`:
  - Tool `review_case(case_id)` gắn `_meta.ui.resourceUri = "ui://case-review/review.html"` (MIME `text/html;profile=mcp-app`), trả `structuredContent` gồm assessment, refund, timeline trace và kiểm tra liên kết `tool_result_consumed` cho từng `evidence_ref` (phát hiện ref "không liên kết").
  - Tool `flag_case(case_id, reason_code)` chỉ cho UI gọi (`_meta.ui.visibility = ["app"]`), validate `CASE_ID_PATTERN` (chặn `../secrets`) + `reason_code`, idempotent khi ghi vào `review/flags.jsonl`.
  - Tool `list_cases()` và `list_flagged()` cho model; UI tự chứa `advanced/mcp_apps/review.html` giao tiếp `postMessage` JSON-RPC (`event.source === window.parent`), chỉ render bằng `textContent` (không dùng `innerHTML`).
- **Kiểm thử:** `pytest -q advanced/tests/test_mcp_apps.py` (**1 passed**, dùng `mcp.Client(server)` in-process).
- **Ảnh chụp demo (`advanced/mcp_apps/demo_host.py`, duyệt `L3A_MOCK_021` và đánh dấu `LOW_CONFIDENCE`):**

![MCP Apps Case Review UI](assets/mcp-apps-demo.png)

### 6.2 Bonus 2 · AG-UI (`advanced/ag_ui/`, +5đ)
- **Triển khai:** Web app 2 khung (`advanced/ag_ui/app.py`, `observers.py`, `index.html`), bọc `solve_case()` bằng `ObservingGateway` và `ObservingTrace` (không sửa `workflow.py`; trace demo ghi riêng vào `traces/agui-trace.jsonl`):
  - **Khung Timeline:** Stream SSE (`ag_ui.encoder.EventEncoder`) theo đúng thứ tự `RUN_STARTED` → `STATE_SNAPSHOT` → `STEP_*` / `TOOL_CALL_START..RESULT` (chỉ mang tóm tắt `{evidence_ref, domain, found}`) / `STATE_DELTA` (JSON Patch) → `TEXT_MESSAGE_*` → `RUN_FINISHED` (hoặc `RUN_ERROR` khi lỗi).
  - **Khung Chat:** Hỏi tiếp trong cùng `threadId` (*"Hoàn bao nhiêu?"*, *"Ai chịu trách nhiệm?"*, *"Bằng chứng nào?"*), trả lời hoàn toàn từ `output` vừa giải.
- **Kiểm thử:** `pytest -q advanced/tests/test_ag_ui.py` (**2 passed** — kiểm tra thứ tự event, JSON Patch snapshot+delta đủ 5 loại event workflow, chat follow-up và nhánh `RUN_ERROR`).
- **Ảnh chụp demo (`day24 mock-server --fault-rate 0.05` + `advanced/ag_ui/app.py`, điều tra live `L3A_MOCK_021` đạt `DONE` với 67 SSE events và trả lời 2 câu chat):**

![AG-UI Live Timeline and Chat](assets/ag-ui-demo.png)
