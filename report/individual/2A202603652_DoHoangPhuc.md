# Báo cáo Day 24 · Track 3 · Đỗ Hoàng Phúc · 2A202603652

Fork: https://github.com/Codeforlife-MagicWed/K5-L3A-Track3-Day24-DoHoangPhuc-2A202603652-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: <điền mã commit sau khi commit>

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | `0` | `0` | Server không tiêm lỗi 503 nên mọi lời gọi MCP (~366 requests cho 100 case) đều thành công ngay lần thử đầu tiên. |
| `fault=0.05` | `15–25` | `0` | Với 366 requests và tỉ lệ lỗi 5%, số lỗi tạm thời kỳ vọng là ~19 lần. Do `ResilientGateway` retry tối đa `max_attempts=3`, xác suất 1 lời gọi trượt cả 3 lần chỉ là `0.05^3 = 0.000125` (~0.05 case trên 366 lời gọi), nên retry gần như che hết lỗi. |
| `fault=0.2` | `80–110` | `2–5` | Với tỉ lệ lỗi 20%, số lần thử lại tăng mạnh (~366 × 0.2 / 0.8 ≈ 91 lần). Xác suất 1 lời gọi trượt cả 3 lần là `0.2^3 = 0.008`, trên ~366 lời gọi kỳ vọng khoảng 2–4 lời gọi hết retry và làm các case tương ứng rơi về fallback `insufficient_evidence`. |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

<điền đối chiếu>

## 1. Thí nghiệm độ bền

<điền sau khi chạy>

## 2. Naive so với resilient (`day24 simulate`)

<điền sau khi chạy>

## 3. Phân tích 3 case

<điền sau khi chạy>

## 4. Giới hạn

<điền sau khi chạy>

## 5. Ghi nhận hỗ trợ

<điền sau khi chạy>
