# VNPT AI Hackathon 2026 — Track 2 (The Builder)

Repo chứa phần harness chính (`kit/vnpt_agent/`), công cụ theo dõi tiến độ chạy batch (`src/monitor_batch.py`) và tài liệu phân tích thay đổi so với baseline.

## Cấu trúc chính

```text
kit/vnpt_agent/
  agent_v4.py      # Harness chính đang dùng (VNPTBuilderAgentV4, v4.2.0)
  helpers_v4.py    # Tiện ích /tmp/vnpt_kit.py, kiểm tra CPU/RAM, đọc DOCX/Excel/Text
  tools_v4.py      # Khai báo tool hợp nhất và SYSTEM_PROMPT_V4
  agent_v3.py      # Lớp nền: WorkspaceIndex, edit_file, chống gửi trùng, checkpoint
  tools_v3.py
  agent_v2.py      # Lớp nền: nén lịch sử 4 tầng, backoff 429, chốt SHA-256
  tools_v2.py
  trajectory.py    # Ghi trajectory.json chuẩn ATIF-v1.8
src/
  monitor_batch.py # Theo dõi nhanh tiến độ, tốc độ, token và lỗi theo domain
docs/
  05-track-2-the-builder-spec.md        # Đặc tả Track 2 và cách chấm điểm
  07-so-sanh-baseline-va-hien-tai.md    # Chỉnh sửa cụ thể từ baseline đến v4.2.0
```

## Cách thiết lập nhanh

1. Tải bộ kit gốc của ban tổ chức (`vnptai-track2-kit-public-100.zip`) và giải nén vào `kit/` (giữ nguyên các file trong repo này ở `kit/vnpt_agent/`).
2. Cài môi trường Python trong `kit/.venv` theo hướng dẫn của ban tổ chức (`track2 doctor` đạt 15/15).
3. Tự tạo file `kit/.env.team` theo định dạng `KEY=VALUE` (tuyệt đối không commit file này).

## Chạy và theo dõi

Chạy toàn bộ 100 bài bằng `agent_v4.py`:

```powershell
Set-Location kit
$env:PYTHONUTF8="1"
$env:VNPT_ROUTE_MODE="pro"
.\.venv\Scripts\track2.exe batch run --agent vnpt_agent.agent_v4:VNPTBuilderAgentV4 -n 6
```

Theo dõi trực tiếp tiến độ từ thư mục gốc:

```powershell
$env:PYTHONUTF8="1"
kit\.venv\Scripts\python.exe src\monitor_batch.py kit\jobs\<ten_job>
```

Lưu ý: nếu phải dừng ngang `track2 batch` và xóa container cũ, chạy `docker network prune -f` trước khi `resume`. Nếu đổi số luồng song song của job đã tạo, sửa đồng bộ `n_concurrent_trials` trong cả `config.json` lẫn `lock.json`.
