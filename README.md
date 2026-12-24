# VNPT AI Hackathon 2026 — Track 2 (The Builder)

Repo chứa một bộ harness duy nhất không đuôi phiên bản (`kit/vnpt_agent/`), công cụ theo dõi tiến độ chạy batch (`src/monitor_batch.py`) và tài liệu phân tích thay đổi so với baseline.

## Cấu trúc chính

```text
kit/vnpt_agent/
  agent.py         # Lớp điều phối chính VNPTBuilderAgent (smart read_file, edit_file, parallel tool calls, job nền, fallback)
  helpers.py       # Lớp chuyển tiếp tương thích ngược trỏ vào kit/vnpt_agent/helper/
  tools.py         # Khai báo tool hợp nhất và SYSTEM_PROMPT gọn (2.117 ký tự)
  trajectory.py    # Ghi trajectory.json chuẩn ATIF-v1.8
  helper/
    config.py        # Hằng số, ngưỡng giới hạn và regex dùng chung
    compaction.py    # Nén ngữ cảnh, cửa sổ _build_windowed_messages (giữ prefix cache), MIME ảnh
    probe.py         # ENV_PROBE_CMD, tóm tắt cấu trúc tệp đầu bài (FILE_SCHEMA=) và phân tích môi trường
    guards.py        # Chốt an toàn đường dẫn gốc, gợi ý lỗi/timeout, routing, _format_transcript_entry
    workspace.py     # WorkspaceIndex ưu tiên phần quan trọng và gợi ý đường dẫn trùng tên
    container_kit.py # Chuỗi mã nguồn /tmp/vnpt_kit.py (stdlib + HTTP/Excel/DOCX/XML/PDF)
    inspectors.py    # Đọc resource probe, thông báo job nền đủ log, script đọc Excel/Word/text/JSONL
src/
  monitor_batch.py   # Theo dõi trực tiếp tiến độ, tốc độ, token và lỗi theo domain
  audit_job.py       # Kiểm kê chi tiết trajectory sau lượt chạy
  test_vnpt_agent.py # Bộ kiểm tra offline trước khi chạy Docker
docs/
  05-track-2-the-builder-spec.md        # Đặc tả Track 2 và cách chấm điểm
  06-phan-tich-baseline-va-harness.md   # Phân tích gốc rễ giữa baseline và harness
  07-so-sanh-baseline-va-hien-tai.md    # Chỉnh sửa cụ thể từ baseline đến bản hiện tại
```

## Cách thiết lập nhanh

1. Tải bộ kit gốc của ban tổ chức (`vnptai-track2-kit-public-100.zip`) và giải nén vào `kit/` (giữ nguyên các file trong repo này ở `kit/vnpt_agent/`).
2. Cài môi trường Python trong `kit/.venv` theo hướng dẫn của ban tổ chức (`track2 doctor` đạt 15/15).
3. Tự tạo file `kit/.env.team` theo định dạng `KEY=VALUE` (tuyệt đối không commit file này).

## Chạy và theo dõi

Chạy toàn bộ 100 bài bằng `VNPTBuilderAgent`:

```powershell
Set-Location kit
$env:PYTHONUTF8="1"
$env:VNPT_ROUTE_MODE="balanced"
.\.venv\Scripts\track2.exe batch run --agent vnpt_agent.agent:VNPTBuilderAgent -n 3
```

Theo dõi trực tiếp tiến độ từ thư mục gốc:

```powershell
$env:PYTHONUTF8="1"
kit\.venv\Scripts\python.exe src\monitor_batch.py kit\jobs\<ten_job>
```

Lưu ý:
- Với cổng API VNPT hiện tại, chạy 3 bài song song (`-n 3`) ổn định hơn `-n 6` (tránh nghẽn cổng API).
- Nếu phải dừng ngang `track2 batch` và xóa container cũ, chạy `docker network prune -f` trước khi `resume`.
- Nếu đổi số luồng song song của job đã tạo, sửa đồng bộ `n_concurrent_trials` trong cả `config.json` lẫn `lock.json`.
