# VNPT AI Hackathon 2026 — Track 2 (The Builder)

Repo chứa một bộ harness duy nhất không đánh số phiên bản (`kit/vnpt_agent/`), công cụ theo dõi tiến độ chạy batch (`src/monitor_batch.py`) và tài liệu đối chiếu thay đổi so với baseline.

## Cấu trúc chính

```text
kit/vnpt_agent/
  agent.py            # Lớp điều phối chính VNPTBuilderAgent (song song/job nền, lưu trữ /tmp/work/, GUI, fallback)
  helpers.py          # Lớp chuyển tiếp tương thích ngược trỏ vào kit/vnpt_agent/helper/
  tools.py            # Khai báo tool và build_system_prompt lọc theo bề mặt
  trajectory.py       # Ghi trajectory.json chuẩn ATIF-v1.8
  helper/
    config.py         # Hằng số, ngưỡng giới hạn và regex dùng chung
    compaction.py     # Nén ngữ cảnh, cửa sổ _build_windowed_messages (giữ prefix cache), MIME ảnh
    context_manager.py # ContextBudget tách raw/sent, nén epoch-frozen, giữ chữ ký lỗi qua compaction
    controller.py     # Theo dõi độ trễ thực, ProgressTracker chống lách hash nbytes và định tuyến model
    probe.py          # ENV_PROBE_CMD (cổng 8080/80/8000/3000/5000), FILE_SCHEMA= và phân tích môi trường
    guards.py         # Chốt an toàn đường dẫn gốc, idempotency exec_python, kiểm tra lệnh
    gui_driver.py     # Chuẩn hóa action/keys GUI, combo-safe blocked keys, lọc thao tác ghi thật
    runtime.py        # ActionLog, OutputReport và kiểm tra đường dẫn /app/output/*
    workspace.py      # WorkspaceIndex ưu tiên phần quan trọng và gợi ý đường dẫn trùng tên
    container_kit.py  # Chuỗi mã nguồn /tmp/vnpt_kit.py (stdlib + HTTP/Excel/DOCX/XML/PDF)
    inspectors.py     # Đọc resource probe, thông báo job nền đủ log, script đọc Excel/Word/text/JSONL
    png_grid.py       # Vẽ lưới tọa độ host-side thuần Pillow, đặc trưng ảnh 16×9 và phát hiện đổi màn hình 3 tầng
    skills.py         # 7 gói hướng dẫn ngắn chèn tĩnh theo đúng bề mặt nhiệm vụ
    verifier.py       # Bộ rà soát chéo trước finish (red-team)
    verifier_exec.py  # Kiểm 100% file đầu ra, checklist JSON mặc định FAIL và báo cáo theo bề mặt
    vn_encoding.py    # Giải mã TCVN3/VNI bằng chấm điểm chính tả, decode_vn_bytes (UTF-8 trước cp1258) và đối chiếu tên riêng lệch dấu (match_vn_entity)
    vision.py         # Tách luồng OCR ảnh/PDF thích ứng (PNG 200dpi high_precision, tự nâng cấp v-swift -> v-pro ở 1800px, cảnh báo pdftoppm lỗi một phần)
src/
  monitor_batch.py    # Theo dõi trực tiếp tiến độ, tốc độ, token và lỗi theo domain
  audit_job.py        # Kiểm kê chi tiết trajectory sau lượt chạy
  test_vnpt_agent.py  # Bộ kiểm tra offline cục bộ trước khi chạy Docker (gitignored)
  job_metrics.py      # Hàm dùng chung đọc cấu trúc trial phẳng/lồng, thời gian agent thực và lọc lỗi JSON thật
  compare_jobs.py     # Đối chiếu nhanh chỉ số giữa hai job (bước, token, lỗi, thời gian)
  smoke_eval.py       # Đánh giá gọn các lượt smoke/canary trên cả layout phẳng và lồng
  ab_compare.py       # So sánh A/B giữa hai chế độ định tuyến hoặc bản harness
  peek_job.py         # Xem nhanh tiến độ/kết quả một job
docs/
  05-track-2-the-builder-spec.md        # Đặc tả Track 2 và cách chấm điểm
  07-so-sanh-baseline-va-hien-tai.md    # Đối chiếu thay đổi, số liệu Docker và các điểm còn mở
```

## Cách thiết lập nhanh

1. Tải bộ kit gốc của ban tổ chức (`vnptai-track2-kit-public-100.zip`) và giải nén vào `kit/` (giữ nguyên các file trong repo này ở `kit/vnpt_agent/`).
2. Cài môi trường Python trong `kit/.venv` theo hướng dẫn của ban tổ chức (`track2 doctor` đạt 15/15).
3. Tự tạo file `kit/.env.team` theo định dạng `KEY=VALUE` (tuyệt đối không commit file này).

## Kiểm tra offline, chạy và theo dõi

Kiểm tra offline trước khi chạy Docker (nếu có `src/test_vnpt_agent.py` cục bộ):

```powershell
$env:PYTHONUTF8="1"
kit\.venv\Scripts\python.exe src\test_vnpt_agent.py
```

Chạy toàn bộ 100 bài bằng `VNPTBuilderAgent`:

```powershell
Set-Location kit
$env:PYTHONUTF8="1"
$env:VNPT_ROUTE_MODE="balanced"
.\.venv\Scripts\track2.exe batch run --agent vnpt_agent.agent:VNPTBuilderAgent -n 3
```

Tùy chọn lưu ảnh gốc, ảnh lưới và `trace.jsonl` khi cần phân tích bài GUI (mặc định tắt):

```powershell
$env:VNPT_SAVE_GUI_TRACE="1"
$env:VNPT_GUI_TRACE_DIR="c:\prc\VNPT\kit\jobs\<ten_job>\_gui_trace"
```

Theo dõi trực tiếp tiến độ từ thư mục gốc:

```powershell
$env:PYTHONUTF8="1"
kit\.venv\Scripts\python.exe src\monitor_batch.py kit\jobs\<ten_job>
```

Lưu ý:
- Với cổng API VNPT và RAM Docker hiện tại (`~7,43 GB`), chạy `2–3` bài song song (`-n 2` hoặc `-n 3`) ổn định hơn `-n 6`.
- Nếu phải dừng ngang `track2 batch` và xóa container cũ, chạy `docker network prune -f` trước khi `resume`.
- Nếu đổi số luồng song song của job đã tạo, sửa đồng bộ `n_concurrent_trials` trong cả `config.json` lẫn `lock.json`.
- Không đưa `kit/.env.team`, `kit/jobs/` hay `batch_*.zip` lên Git.
