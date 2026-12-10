# Bài tập nâng cao (Bonus) · Day 24 · Track 3

Thư mục này chứa cả 2 bài tập nâng cao:

1. **`advanced/mcp_apps/` (Bonus 1 · MCP Apps, +5đ):** MCP server `case-review` đọc `outputs/` và `traces/`, trả giao diện HTML tự chứa `ui://case-review/review.html` để duyệt case và đánh dấu `flag_case` (idempotent, chỉ cho UI gọi, lưu vào `review/flags.jsonl`).
2. **`advanced/ag_ui/` (Bonus 2 · AG-UI, +5đ):** Web app 2 khung (**Timeline** stream trực tiếp sự kiện SSE khi chạy `solve_case()` qua `ObservingGateway` / `ObservingTrace`, không sửa `workflow.py` + **Chat** trả lời câu hỏi tiếp theo chỉ từ output đã có).

## Cài đặt

```powershell
python -m pip install -e ".[dev,advanced]"
```

## Chạy toàn bộ test (offline, in-process)

```powershell
$env:PYTHONPATH = "."
pytest -q advanced/tests/
```

## Chạy demo Bonus 1 · MCP Apps

- **MCP server chuẩn (`streamable-http`):**
  ```powershell
  $env:PYTHONPATH = "."
  python -m advanced.mcp_apps.server
  ```
- **Host demo trên trình duyệt (iframe sandbox + `postMessage` JSON-RPC):**
  ```powershell
  $env:PYTHONPATH = "."
  python -m advanced.mcp_apps.demo_host
  ```
  Mở `http://127.0.0.1:8021`, chọn case (vd `L3A_MOCK_021`, `L3A_MOCK_007`, `L3A_MOCK_001`) để xem kết luận, timeline trace, liên kết `evidence_ref` và bấm **Đánh dấu Case**.

## Chạy demo Bonus 2 · AG-UI

1. Bật Evidence Gateway ở terminal riêng (có thể thêm `--fault-rate 0.05` để thấy retry):
   ```powershell
   day24 mock-server --fault-rate 0.05
   ```
2. Chạy web app AG-UI:
   ```powershell
   $env:PYTHONPATH = "."
   python -m advanced.ag_ui.app
   ```
3. Mở `http://127.0.0.1:8022`, chọn `case_id`, bấm **Chạy điều tra (SSE)** để xem timeline & MCP tool call cập nhật trực tiếp, sau đó hỏi tiếp ở khung **Chat** bên phải. Trace của demo được ghi riêng vào `traces/agui-trace.jsonl`.
