# VNPT AI Hackathon 2026 — Track 2 (The Builder)

Repo chứa bộ harness gọn duy nhất `kit/vnpt_agent/` (`10` tệp phẳng, ~`3.200` dòng, `0` `except Exception`), công cụ chạy/theo dõi batch Vòng 1 và cấu hình đóng gói Docker Vòng 2.

## Cấu trúc chính

```text
kit/vnpt_agent/
  __init__.py         # Khai báo gói
  agent.py            # Điểm vào Harbor VNPTBuilderAgent (setup offline wheels, vòng lặp điều phối)
  llm.py              # Chọn model (v-flash/v-swift/v-pro), failover 429 chéo pool, timeout
  context.py          # StateCard, ước lượng token (chars/2.4), nén ngữ cảnh theo lượt & lọc v-flash
  skills.py           # Gói hướng dẫn nghiệp vụ nạp theo nhu cầu bề mặt
  tools.py            # Định nghĩa công cụ, bảo vệ dữ liệu gốc/Xvfb/cookie/AST, phát hiện lặp hệt
  kit_py.py           # Module nhúng /tmp/vnpt_kit.py (HTTP/session/form 2 bước, CSV/XLSX/PDF, plan)
  gui.py              # Điều khiển màn hình X11 (xdotool/ảnh lưới) và HTTP gui.local:8000 (khi có token)
  vision.py           # OCR ảnh/PDF song song có Semaphore(2), failover 429, nâng cấp v-pro
  trajectory.py       # Ghi trajectory.json chuẩn ATIF-v1.8
src/
  run_batch.ps1       # Khởi chạy batch/smoke đồng bộ env host & --ae
  monitor_batch.py    # Theo dõi tiến độ, tốc độ, token và lỗi theo domain
  compare_jobs.py     # So sánh chỉ số giữa hai job
  smoke_eval.py       # Đánh giá các lượt smoke
  audit_job.py        # Kiểm kê trajectory sau lượt chạy
  job_metrics.py      # Hàm đọc chỉ số trial phẳng/lồng
  peek_job.py         # Xem nhanh trạng thái một job
  ab_compare.py       # Đối chiếu A/B cục bộ
  pack_round2.sh      # Dựng, tự kiểm và đóng gói Docker/code.zip Vòng 2 (chạy trong WSL)
Dockerfile            # Image linux/amd64, Python 3.12, harbor==0.27.0, offline wheels
submission.json       # {"agent_import_path": "vnpt_agent.agent:VNPTBuilderAgent"}
requirements.txt      # Thư viện Python cho image harness Vòng 2
docs/
  05-track-2-the-builder-spec.md
  07-so-sanh-baseline-va-hien-tai.md
  VNPT-AI-Hackathon-2026_LLM-API-Integration_v1.2.pdf
  Tài_liệu_mô_tả_phương_thức_nộp_bài_Track_2_The_Builder_Vòng_2.pdf
```

## Vòng 1 — Kiểm tra và chạy batch

```powershell
# 1. Kiểm tra offline
$env:PYTHONUTF8="1"
kit\.venv\Scripts\python.exe scratch\verify_clean.py

# 2. Chạy toàn bộ 100 bài (cấu hình balanced mặc định, VNPT_SWIFT_THINKING=1)
src\run_batch.ps1 -JobName b0021 -Concurrency 2

# 3. Theo dõi trực tiếp
$env:PYTHONUTF8="1"
kit\.venv\Scripts\python.exe src\monitor_batch.py kit\jobs\b0021
```

Lưu ý:
- Khi dừng ngang `track2 batch`, chạy `docker network prune -f` trước khi chạy tiếp.
- Không đưa `.env*`, `kit/jobs/`, `kit/jobs_ref/` hay `batch_*.zip` lên Git.

## Vòng 2 — Dựng & đóng gói Docker (chạy trong WSL Ubuntu)

Hạn nộp Vòng 2: **31/12/2026 (`00:00–23:59`, tối đa `3` lần, tính lần cuối)**. Yêu cầu: `code.zip` (`<= 1 GB`, có `submission.json`, `vnpt_agent/`, `Dockerfile`, `requirements.txt`, `README.md`, `bao_cao_ky_thuat.pdf <= 5 trang`) và `image.tar.gz` (`<= 2 GB`, `linux/amd64`, Python 3.12, `harbor==0.27.0`, `WORKDIR /harness`, chạy được `--read-only --network none --user 65534:65534`).

```bash
# Chạy trong WSL Ubuntu (sau khi đặt bao_cao_ky_thuat.pdf ở gốc repo)
bash src/pack_round2.sh
```

Kiểm tra `SHA256SUMS.txt` trong `dist_round2/`, tải `code.zip` và `image.tar.gz` lên Google Drive (chia sẻ *"Bất kỳ ai có đường liên kết"*), dán link tệp và mã sha256 lên cổng thi.
