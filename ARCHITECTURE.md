# Architecture Record · Day 24 · Track 3

Tài liệu mô tả kiến trúc hệ multi-agent trong `src/student_agent/workflow.py` (cùng hạ tầng sẵn có trong `src/student_agent/`).

## 1. System overview

Mỗi vụ án đi từ `inputs/<case_id>.json` qua `day24 run` vào `solve_case(case, gateway, trace)`:

```text
inputs/<case_id>.json
  └─► Coordinator (triage bằng từ khóa, điều phối, ghép output nháp)
        ├─► order-agent     ──► ResilientGateway ──► MCP: get_order, get_order_items, get_seller
        ├─► refund-agent    ──► ResilientGateway ──► MCP: get_refunds
        ├─► shipment-agent  ──► ResilientGateway ──► MCP: get_shipment
        ├─► payment-agent   ──► ResilientGateway ──► MCP: get_payments
        ├─► policy-agent    ──► ResilientGateway ──► MCP: get_policy(topic)
        └─► verifier (không gọi MCP; kiểm tra chéo invariants, hạ cấp nếu sai)
              └─► outputs/<case_id>.json + traces/trace.jsonl
```

Mọi dữ liệu nghiệp vụ chỉ đi qua `ResilientGateway` (MCP over HTTP với Bearer `MCP_API_KEY`); code học viên không bao giờ đọc trực tiếp file dữ liệu của server.

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Tool được phép gọi | Output / handoff |
| --- | --- | --- | --- | --- |
| `coordinator` | `case` (`case_id`, `referenced_order_ids`, `customer_message`) | Phân loại sơ bộ hướng điều tra (`_classify_complaint_hint`), giao việc (`task_assigned`), ghép kết quả từ specialist thành bản nháp output | Không gọi tool MCP | Gửi `task_assigned` tới specialist; chuyển bản nháp sang `verifier` |
| `order-agent` | `case_id`, `order_id` | Xác nhận đơn hàng tồn tại (`found=true/false`), lấy trạng thái đơn, danh sách item (`price`, `freight_value`, `shipping_limit_date`) và thông tin seller khi `unavailable` | `get_order`, `get_order_items`, `get_seller` | `ORDER_FOUND_*`, `ORDER_NOT_FOUND`, `ITEMS_LOADED`, `UNAVAILABLE_ITEMS_CHECKED` |
| `refund-agent` | `case_id`, `order_id` | Kiểm tra lệnh hoàn tiền hiện có (`failed` hay `pending`) cho đơn hủy/hết hàng hoặc khiếu nại hoàn tiền | `get_refunds` | `REFUND_FAILED`, `REFUND_PENDING`, `NO_ACTIVE_REFUND` |
| `shipment-agent` | `case_id`, `order_id`, `order_data`, `items` | Kiểm tra ngày giao thực tế theo hãng vận chuyển, phát hiện xung đột `order` vs `shipment`, tính trễ theo ngày lịch và xác định trách nhiệm seller vs logistics | `get_shipment` | `LATE_DELIVERY_SELLER`, `LATE_DELIVERY_LOGISTICS`, `DELIVERED_ON_TIME`, `DELIVERY_EVIDENCE_INCOMPLETE` |
| `payment-agent` | `case_id`, `order_id`, `items_total` | Tính tổng tiền `captured`, phát hiện trừ trùng (cùng `authorization_id` + số tiền), thu thừa (`total_captured > items_total`) hoặc trả nhiều phần hợp lệ | `get_payments` | `CAPTURED_PAYMENTS_FOUND`, `DUPLICATE_CAPTURE_DETECTED`, `PAYMENT_OVERCHARGE_DETECTED`, `VALID_SPLIT_PAYMENT`, `PAYMENT_MATCHES_ORDER_TOTAL` |
| `policy-agent` | `case_id`, `topic` | Tra cứu chính sách nghiệp vụ chính thức (`refund`, `refund_sla`, `late_delivery`, `payments`, `data_sources`) và ghi `policy_decided` | `get_policy` | `POLICY_<TOPIC>_READY` |
| `verifier` | Bản nháp output + tập `known_refs` đã nhận trong case | Kiểm tra chéo tất cả invariant trước khi chốt; hạ cấp về `insufficient_evidence` / `needs_investigation` nếu phát hiện mâu thuẫn | Không gọi tool MCP | `verification_completed` (`PASS` hoặc `DEGRADED_*`) |

## 3. Giao tiếp giữa các agent

- **Message envelope & correlation:** Mọi lời gọi và sự kiện trace đều gắn chặt theo `case_id` duy nhất. Coordinator truyền dữ liệu đã chuẩn hóa (`order_id`, `order_data`, `items`, `used_refs`, `known_refs`) giữa các bước và chỉ ghi nhận quyết định quan sát được (`decision_code`), không ghi nội dung suy luận riêng hay prompt.
- **Điều kiện handoff & tránh vòng lặp:** Luồng điều phối là đồ thị có hướng không chu trình (DAG) đi theo thứ tự ưu tiên cố định:
  1. `order-agent` (`found=false` → dừng sớm, chuyển thẳng `verifier`).
  2. `refund-agent` (nếu có `failed`/`pending` → gọi `policy-agent("refund_sla")` → `verifier`).
  3. Nhánh `canceled`/`unavailable` → `payment-agent` → `policy-agent("refund")` → `verifier`.
  4. Nhánh `shipment` → `shipment-agent` (→ `policy-agent("data_sources")` nếu xung đột) → `policy-agent("late_delivery")` (giao đúng hạn thì dừng sớm với `unsupported_claim`; giao trễ mới gọi `order-agent` lấy `items`) → `verifier`.
  5. Nhánh `payment` → `order-agent` (`items`) → `payment-agent` → `policy-agent("payments")` → `verifier`.
- **Timeout:** Mỗi lời gọi MCP bị giới hạn bởi `call_timeout = 60s` trong `ResilientGateway` (`resilience.py`); không có vòng lặp thử lại vô hạn ở tầng agent.

## 4. Evidence lifecycle

1. **Thu thập & kiểm tra contract:** Mọi phản hồi từ `gateway.call(...)` được `EvidenceGateway` kiểm tra tự động theo schema `mcp-evidence-response-v1.schema.json`.
2. **Cách ly theo `case_id`:** `known_refs` và `used_refs` được khởi tạo mới cho từng lần gọi `solve_case()`; `ResilientGateway` đưa `case_id` vào khóa idempotency SHA-256 và gọi `forget_case()` khi kết thúc case, đảm bảo không bao giờ dùng chéo evidence giữa hai case.
3. **Liên kết trace & output:** Mỗi khi một agent sử dụng evidence cho kết luận, agent thêm `evidence_ref` vào `used_refs` và emit `tool_result_consumed` với chính `evidence_ref` đó. Các lời gọi không đóng góp vào kết luận (ví dụ `get_refunds` trả rỗng `[]`) không được trích dẫn thừa trong `evidence_refs` để giữ precision cao.
4. **Bằng chứng vắng mặt:** Khi `get_order` trả `data.found = false`, `evidence_ref` vẫn được ghi nhận vào `tool_result_consumed` và `output["evidence_refs"]` để chứng minh kết luận `insufficient_evidence`.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event / code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần (`max_attempts=3`), exponential backoff + jitter, `call_timeout=60s` (`resilience.py`) | Hết retry thì raise `GatewayError(transient)`, CLI ghi output `insufficient_evidence` (`confidence=0.2`, hoàn `0 BRL`) qua `fallback.py` | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Not found / invalid request | Không: cache âm theo idempotency key; riêng entity không tồn tại thuộc case trả `data.found=false` | `order-agent` kết luận `insufficient_evidence` với `evidence_ref` của `found=false`; lỗi scope rơi vào fallback CLI | `handoff` (`ORDER_NOT_FOUND`), `verification_completed` (`PASS` hoặc `FALLBACK_TOOL_NOT_FOUND`) |
| Response sai evidence contract | Không | Fallback, tuyệt đối không dùng dữ liệu hỏng | `verification_completed`, `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Không áp dụng (hệ dùng rules-only, `LLM_PROVIDER` trống); nếu bật LLM sẽ failover + circuit breaker qua `llm_gateway.py` | Rule fallback bắt buộc (`_classify_complaint_hint`) | Không trace prompt |
| Source conflict (`order.delivered_at` vs `shipment.delivered_at`) | Không | `shipment-agent` gọi `policy-agent` với `get_policy(topic="data_sources")`, chọn nguồn `shipment` theo chính sách và ghi đầy đủ vào `data_conflicts` | `policy_decided` (`RESOLVE_DELIVERY_DATE_CONFLICT`), `verification_completed` (`PASS`) |
| Invalid specialist result (lệch tổng tiền, `no_action` có hoàn tiền, ref không hợp lệ) | Không | `verifier` (`_verify_output`) không sửa số liệu cho đẹp mà hạ cấp kết luận về `insufficient_evidence` / `needs_investigation`, `confidence <= 0.25`, hoàn `0 BRL` | `verification_completed`, `DEGRADED_<REASON>` |

Kiểm thử offline đã xác nhận bằng `day24 simulate` và `pytest -q` (65 passed).

## 6. Verification invariants

Trước khi finalize, `_verify_output` kiểm tra 6 bất biến sau:
1. **Evidence ownership & uniqueness:** Mọi `evidence_ref` trong `output["evidence_refs"]` phải nằm trong `known_refs` (thật sự nhận từ MCP trong cùng `case_id`), loại bỏ trùng lặp và giới hạn tối đa 30 phần tử.
2. **Money totals:** Tổng `refund_lines[].amount_brl` (làm tròn 2 chữ số thập phân) phải khớp `financial_resolution.recommended_refund_brl` trong sai số `<= 0.01`.
3. **Status / refund consistency:** `case_status == "no_action"` bắt buộc `recommended_refund_brl == 0.0` và `refund_lines == []`.
4. **Action consistency:** `case_status == "action_required"` bắt buộc có ít nhất 1 hành động trong `resolution_actions`, không trùng lặp.
5. **Insufficient evidence guard:** `primary_issue == "insufficient_evidence"` bắt buộc không có tiền hoàn (`0.0 BRL`) và `confidence <= 0.4` (đặt về `0.25`).
6. **Confidence bounds & schema:** `0.0 <= confidence <= 1.0`; `day24 validate` kiểm tra toàn bộ `outputs/` và `traces/trace.jsonl` theo JSON Schema `day24-l3a-output-v2` và `day24-trace-event-v1`.

## 7. Reproducibility

- **Môi trường:** Python 3.12.4 trong `.venv`, cài editable `pip install -e ".[dev]"` theo `pyproject.toml` (`mcp>=2,<3`, `httpx2>=2,<3`, `jsonschema[format]>=4.25,<5`, `python-dotenv>=1.1,<2`, `pytest>=8.4,<9`, `ruff>=0.12,<1`).
- **Chế độ suy luận:** Rules-only (`LLM_PROVIDER=` trống trong `.env`), hoàn toàn xác định (deterministic, không dùng random seed ở phía agent).
- **Lệnh tái lập:**
  ```powershell
  day24 mock-server                  # terminal riêng (fault-rate 0)
  day24 run --note "final"
  day24 validate
  day24 package
  day24 verify --mssv 2A202603652
  ```
- **Giới hạn tài nguyên & bảo mật:** Chạy hoàn toàn trên CPU (~10–12 giây cho 100 case ở `fault=0`), không cần GPU; `.env` và `MCP_API_KEY` bị chặn bởi `.gitignore`, không commit lên repo.
