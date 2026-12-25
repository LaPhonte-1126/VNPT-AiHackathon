# So sánh Baseline (`terminus-2`) và Harness Hiện Tại (`kit/vnpt_agent/`)

Tài liệu này tóm tắt ngắn gọn các thay đổi từ baseline mặc định của ban tổ chức (`terminus-2` chạy `v-swift`) đến bộ harness hiện tại (`kit/vnpt_agent/` tại commit `3c5de33`, ngày 25/12/2026) và cách harness hoạt động.

## 1. Cách harness hoạt động (luồng chính)

1. **Khởi tạo & dò môi trường (`probe.py`, `skills.py`, `tools.py`):** quét cấu trúc file đầu bài (`FILE_SCHEMA=`), dò dịch vụ/API trong container (`ENV_PROBE_CMD` qua các cổng `8080, 80, 8000, 3000, 5000`), phân loại đúng bề mặt (`biz_only`, `pure_cli`, `x11`, `gui_api`), rồi chỉ cấp tool và hướng dẫn tĩnh tương ứng để giữ cố định prefix cache.
2. **Nhịp giải bài 3 pha:** (1) gom đọc file / OCR ảnh song song (`read_file`, `extract_vision`) → (2) viết 1 script Python tính & kiểm tra toàn bộ dữ liệu (`/tmp/work/plan.json`, với bài nhiều mục có thể ghi `/tmp/work/checklist.json` mặc định `pending`) → (3) thực thi ghi thật (HTTP/API hoặc GUI) và read-back kiểm chứng sớm trước mốc mềm `540s`.
3. **Quản lý ngữ cảnh & lỗi (`context_manager.py`, `compaction.py`, `controller.py`):** tách riêng số đo `raw` vs `sent`, đóng băng mốc nén theo epoch để tránh phá KV-cache mỗi lượt, đẩy output dài (`extract_vision > 8KB`, tool output cũ `> 4.5KB`) ra đĩa `/tmp/work/`, giới hạn khôi phục nguyên văn `read_file_cache` tối đa `1` lần/file, đồng thời **giữ lại chữ ký lỗi gần đây** (`[LỖI GIỮ LẠI]`, `[LỖI GẦN ĐÂY]`) để model không lặp lại tham số sai sau khi nén.
4. **An toàn thao tác & định tuyến mô hình (`guards.py`, `gui_driver.py`, `png_grid.py`):** chặn ghi vào dữ liệu gốc, chặn mềm 1 lần khi chạy lại đúng hash script `exec_python` đã ghi HTTP `2xx`, kiểm soát độ trễ thực (`timed_out=True`), tự nâng `v-swift -> v-pro` khi gặp kẹt vòng lặp (đã chuẩn hóa `_obs_hash` bỏ header `nbytes` biến động). Trên GUI, vẽ lưới tọa độ host-side thuần Pillow, dò đổi màn hình 3 tầng + `Abort-on-Surprise`.
5. **Kiểm chứng trước khi `finish` (`verifier.py`, `verifier_exec.py`, `runtime.py`):** kiểm tự động 100% file đầu ra trong `/app/output/*` (0 token LLM), đối chiếu `/tmp/work/checklist.json` bắt `UNVERIFIED_CLAIM`, kiểm kênh ghi đúng theo bề mặt (`biz_only` báo `WRITES_LOG=0` là `BLOCKER`; `gui_api`/`x11` báo `GUI_WRITES_OBSERVED`; `pure_cli` bỏ qua), và chạy Red-Team verifier không lịch sử khi còn đủ thời gian (`min_rem = max(75s, 3 * t_step)`). Quy tắc chống suy đoán cấm điền tạm dữ liệu khi chưa xác minh hoặc sát giờ.

## 2. So sánh tổng quan với baseline

| Hạng mục | Baseline (`terminus-2`) | Hiện tại (`kit/vnpt_agent/`, `3c5de33`) | Tác động chính |
| :--- | :--- | :--- | :--- |
| Cấu trúc | Khối lệnh bash tự do | `1` harness không đánh số phiên bản (`agent.py` + `16` mô-đun trong `helper/`) | Gom chung 1 luồng điều phối, không phân mảnh `v2`/`v3` |
| Tool & prompt | Một bộ cố định | Native `tool_calls` + lọc tool/skill theo `4` bề mặt, prefix cache tĩnh | Tránh gọi nhầm tool, giảm token cố định mỗi bước |
| Xử lý file & OCR | Bash thủ công | `read_file` thống nhất (text, JSON, CSV, XML, `.docx`, `.xlsx`, `.pdf`, ảnh) + `/tmp/vnpt_kit.py` + `extract_vision` song song | Chạy tốt trong container offline; tránh nhồi OCR dài vào ngữ cảnh |
| Quản lý ngữ cảnh | Phình sát `64K` (`d3` tốn `776K` tok) | `ContextBudget` tách `raw`/`sent`, nén epoch-frozen, spill ra `/tmp/work/`, cap khôi phục `read_file_cache` `1` lần/file, giữ chữ ký lỗi | Chặn phình prompt lặp lại (`over12k`, `rst=6–12`) và giảm vỡ cache |
| Xác minh & ghi DB | Tự tin báo xong dù thiếu ghi | `_is_output_write_call` cho mọi `/app/output/*`, `writes.jsonl` không lệch con trỏ (`>50` dòng), Red-Team theo bề mặt, checklist mặc định `FAIL` | Chặn `finish` giả khi chưa ghi DB thật (vd. `d1.s0106` bị bounce ở `s21` và ghi được `38` dòng) |
| Chống lặp & idempotency | Dễ kẹt hoặc gửi trùng | `ProgressTracker` bỏ header `nbytes`, bỏ cảnh báo HTTP/DB giả trên `pure_cli`, idempotency guard cho `exec_python` | Phát hiện kẹt thật, tránh gửi POST trùng khi retry |
| Giao diện GUI | Không có công cụ riêng | `gui_desktop` (`gui.local:8000`) & `x11_gui` (`DISPLAY=:99`), `png_grid.py` thuần Pillow, `coerce_gui_actions`, combo-safe `blocked_gui_keys`, `scroll_stitch` hỗ trợ `scroll_dir`, `Abort-on-Surprise` dùng PNG gốc | Khắc phục lỗi mất lưới, lỗi JSON `actions` dạng string, cuộn sai chiều và chữ thập đỏ ma |
| Định tuyến mô hình | Cố định `v-swift` | `VNPT_ROUTE_MODE=balanced` (phối hợp `v-swift`, `v-flash`, `v-pro`), ghi cả lượt timeout | Cân bằng tốc độ dưới trần `540s` và chất lượng suy luận |

## 3. Cấu trúc tệp `kit/vnpt_agent/`

- `agent.py` (`4.933` dòng): lớp điều phối `VNPTBuilderAgent`.
- `tools.py` (`382` dòng): schema công cụ và `build_system_prompt` (kèm nhịp 3 pha và quy tắc chống suy đoán).
- `trajectory.py` (`94` dòng): ghi `trajectory.json` chuẩn ATIF-v1.8.
- `helpers.py` (`24` dòng): lớp chuyển tiếp tương thích ngược trỏ vào `helper/`.
- `helper/` (`16` mô-đun): `config.py` (`81`), `compaction.py` (`345`), `context_manager.py` (`357`), `controller.py` (`286`), `container_kit.py` (`1.863`), `guards.py` (`420`), `gui_driver.py` (`561`), `inspectors.py` (`452`), `png_grid.py` (`658`), `probe.py` (`399`), `runtime.py` (`227`), `skills.py` (`129`), `verifier.py` (`173`), `verifier_exec.py` (`291`), `vn_encoding.py` (`201`), `workspace.py` (`272`).

## 4. Kết quả thực tế qua các mốc chính

| Lượt chạy | Quy mô / Commit | Hoàn tất (`fin`) | Token / Thời gian | Ghi chú nổi bật |
| :--- | :--- | :--- | :--- | :--- |
| Baseline `terminus-2` (`v-swift`) | Mẫu `d1–d4` | — | Dự phóng `~61,9M / 100` | `429` ×2 ở `-n 2`, `d3` ngốn `776K` token |
| `b0002` (`v-pro`) | `100/100`, `-n 3` | `56/100` | `35,87M` / TB `437,7s` | Điểm portal gần nhất: **`47,3 / 100`**, `protected_changed=0` |
| `smoke_gui_fix7` (`a26422a`) | `x11` + `biz_only` | `2/2` | `384K` (`d2`), `1,05M` (`d5`) | `d2.duyet-chi-quy.s0101` khớp **5/5 DB + `answer.json`** |
| `smoke_fix8` (`750fb62`) | `pure_cli` + `biz_only` | `2/2` | `142K` (`d3`), `582K` (`d5`) | `d3.s0100` giảm `59%` bước / `76%` tok; `d5.s0100` giảm `35%` bước / `45%` tok |
| `b0009` (`750fb62`, dừng sớm) | `23/100`, `-n 3` | `16/23` | `9,44M` (dự phóng `~41M / 100`) | Máy ngủ ~96 phút gây 3 timeout `d2`; `9/17` `d1` `db_diff n=0`; `over12k=37,7%`, `rst=6–12` → cơ sở cho Wave 1 & Wave 2 |
| **Offline `3c5de33` (Wave 1 + 2)** | `test_vnpt_agent.py` (`#1–#36`) + AST | Đạt toàn bộ | `BENCH_PNG_GRID_3TIER_MS=57,9` | `AST_SCAN files=23 errs=0`; **chưa có điểm portal live** |

*(Lưu ý: hạn mức được ban tổ chức đặt ở mức **150 triệu token/ngày**, tính chung cho 3 model.)*

## 5. Chưa xác minh & lưu ý vận hành

- Commit `3c5de33` (Wave 1 + Wave 2) đã đạt toàn bộ kiểm tra offline và đang sẵn sàng đánh giá live trên đủ `4` bề mặt (đo trực tiếp `over12k`, `rst <= 1`, `db_diff n > 0`, `0` false red-team bounce) trước khi chạy batch chính thức nộp portal.
- Khi dừng ngang `track2 batch` và xóa container cũ, luôn chạy `docker network prune -f` trước khi chạy lại để tránh hết dải mạng bridge.
- Gói nộp chính thức (`track2 batch run`) phải chạy liền 1 lượt với key đội trong `kit/.env.team`; tuyệt đối không đưa `kit/.env.*`, `kit/jobs/` hay `batch_*.zip` lên Git.
