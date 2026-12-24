# So sánh Baseline (`terminus-2`) và Harness Hiện Tại (`kit/vnpt_agent/`)

Tài liệu này tóm tắt chỉnh sửa giữa baseline mặc định của ban tổ chức (`terminus-2` chạy `v-swift`) và bộ harness duy nhất hiện tại (`kit/vnpt_agent/` kèm `kit/vnpt_agent/helper/`), kèm số liệu thực tế đã đo trên Docker đến commit `235f225` (24/12/2026).

## 1. Bảng so sánh tổng quan

| Hạng mục | Baseline (`terminus-2`) | Hiện tại (`kit/vnpt_agent/`) | Lý do thay đổi |
| :--- | :--- | :--- | :--- |
| Cấu trúc mã nguồn | Không áp dụng | 1 bộ tệp không đánh số phiên bản (`agent.py`, `helpers.py`, `tools.py`, `trajectory.py`) + `11` mô-đun phụ trong `helper/` | Giữ luồng điều phối thống nhất, không phân mảnh `v2`/`v3`/`v4` |
| Gọi công cụ & prompt theo bề mặt | Khối lệnh bash tự do | Native OpenAI `tool_calls`; `build_system_prompt` lọc phần mô tả và ẩn tool không liên quan theo bề mặt (giảm `~3,9–4,2K` ký tự cố định mỗi bước) | Tránh gọi nhầm tool GUI ở bài CLI và hạ token/bước |
| Chạy song song & job nền | Tuần tự từng lệnh | `parallel_tool_calls=True`, `run_parallel` (giới hạn theo CPU/RAM), `start_job`/`check_jobs`/`kill_job` có `setsid` và log `/tmp/work/jobs/j*.out` | Giảm lượt chờ ở pha đọc dữ liệu/OCR, dùng chung `_check_bash_guards` |
| Đọc tệp và tiền xử lý | Bash thủ công (`cat`, cài `tesseract`) | Tiền xử lý `FILE_SCHEMA=` đầu bài + `read_file` thống nhất (text, JSON, CSV, XML, `.docx`, `.xlsx`/`.xls`, `.pdf` tự OCR, ảnh) + `/tmp/vnpt_kit.py` thuần stdlib | Bao phủ `403` `.pdf`, `138` `.png`, `29` `.xlsx`, `16` `.xml`, `14` `.docx` khi container không có internet |
| Lập kế hoạch & skill theo bề mặt | Không có | `pin_fact(key='plan')` / `key='policy'`, bộ giám sát nhắc lập kế hoạch và chặn lặp trượt ngang dòng; `skills.py` chèn tĩnh `7` hướng dẫn ngắn ở bước `1` | Giảm làm mò/lặp thao tác cũ mà vẫn giữ nguyên prefix cache |
| Lưu trữ & nén ngữ cảnh | Context phình sát `64K` (`776K` token trên `d3`) | `_build_windowed_messages` giữ prefix cache tĩnh; `MAX_HISTORY_CHARS=38.000`; giữ đủ đầu ra tràn tới `20M` ký tự tại `/tmp/work/outputs/cmd_*.txt`, lịch sử `/tmp/work/history.jsonl`, cache `/tmp/work/ocr/*.txt` | Khóa phẳng token/bước nhưng vẫn tra lại được dữ liệu cũ không bị mất |
| Bảo toàn dữ liệu gốc (`g.gate`) | Chỉ nhắc trong prompt | Kiểm tra SHA-256 trước `finish` và chặn trực tiếp `write_file`/`edit_file` vào thư mục gốc được bảo vệ | Chốt chấm `g.gate` đánh rớt nếu sửa/xóa nhầm dữ liệu gốc |
| Giao diện GUI & lưới tọa độ | Không có công cụ riêng | `gui_desktop` (`gui.local:8000`) & `x11_gui` (`DISPLAY=:99`); `png_grid.py` vẽ lưới tọa độ host-side thuần stdlib (khắc phục lỗi thiếu `PIL` ở `67/76` lượt GUI trước đây); `triple_click` tách `[click, ctrl+a]` (`gui_desktop`) / `click 1 + ctrl+a` (`x11_gui`); `drag` chuẩn hóa `end_x/end_y → to_x/to_y`; `scroll dy` trong `[-10, 10]` | Hết hoàn toàn lỗi HTTP `400` (`51 → 0` trên `smoke_3tier`), không còn mất lưới tọa độ |
| Phát hiện đổi màn hình & trace | So mã byte tuyệt đối | `png_grid.py` đo đặc trưng lưới `16×9` từ thumbnail `64×36`, `ROI ±80px`, `scroll_shift`, lịch sử `5` trạng thái; `classify_screen_change` (`none`, `micro_visual`, `cyclic_repeat`, `local_ui`, `scroll_moved`, `structural`); opt-in `VNPT_SAVE_GUI_TRACE=1` lưu ảnh gốc/lưới + `trace.jsonl` | Tránh bị nhiễu hover/byte nhỏ đánh lừa và cho phép đo kiểm trên ảnh thật |
| Định tuyến mô hình | Cố định `v-swift` | Mặc định `VNPT_ROUTE_MODE=balanced` (kết hợp `v-swift` cho CLI/điều hướng nhanh, `v-pro` cho bước khó/kẹt/soi ảnh chi tiết/rà cuối), fallback khi LLM timeout | Đủ tốc độ dưới trần mềm `540s` trong khi vẫn giữ suy luận sâu đúng chỗ |

## 2. Cấu trúc mô-đun hiện tại (`kit/vnpt_agent/`)

- `agent.py` (`3.894` dòng): lớp điều phối `VNPTBuilderAgent`.
- `tools.py` (`357` dòng): schema công cụ và `build_system_prompt` theo bề mặt.
- `trajectory.py` (`85` dòng): ghi `trajectory.json` chuẩn ATIF-v1.8.
- `helpers.py` (`22` dòng): lớp chuyển tiếp tương thích ngược trỏ vào `helper/`.
- `helper/` (`11` mô-đun): `config.py` (`77`), `compaction.py` (`322`), `probe.py` (`279`), `guards.py` (`322`), `workspace.py` (`254`), `container_kit.py` (`1.691`), `inspectors.py` (`436`), `png_grid.py` (`666`), `skills.py` (`122`), `verifier.py` (`151`), `vn_encoding.py` (`186`).

## 3. Kết quả thực tế qua các mốc Docker

| Lượt chạy | Quy mô / Commit | Hoàn tất (`fin`) | Thời gian TB / Tổng | Token | Ghi chú nổi bật |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Baseline `terminus-2` (`v-swift`) | Mẫu `d1–d4` | — | `~174–315s` (`d1` timeout `655s`) | Dự phóng `~61,9M / 100` | Lỗi HTTP `429` ×2 ở `-n 2`, `d3` ngốn `776K` token |
| `b0002` (`v-pro`) | `100/100`, `-n 3` | `56/100` | `437,7s` | `35,87M` | Điểm thật BTC **`47,3 / 100`**, `err=0`, `protected_changed=0` |
| `smoke_hard` (`67988d7`) | `6` bài khó, `-n 3` | `4/6` | `15m 36s` | `2,72M` | `d1.s0103`, `d2.s0100`, `d3.s0100`, `d4.s0100` đạt; `s0112` dính image cache `0B` cũ |
| `smoke_2` (`f61bd89`) | `2` bài (`s0112`, `s0105`), `-n 2` | `1/2` | `9m 38s` | `1,06M` | `s0112` `fin=True` (`33` bước); `s0105` `fin=False` (`47` bước) |
| `smoke_plan` (`6575c3d`) | `2` bài (`d2.s0100`, `s0105`), `-n 2` | `2/2` | `9m 14s` | `0,56M` | `d2.s0100` giảm còn `15` bước/`229K` tok; `s0105` mới xử lý `1/5` phiếu do thiếu lưới & `3×45s` timeout |
| `smoke_3tier` (`235f225`) | `4` bài GUI (`2 gui_api + 2 x11`), `-n 2` | `3/4` | `11m 32s` | `1,03M` | `0` exc, **`0` HTTP 400**, **`0` timeout `v-pro`**; `d4.s0101` `9` bước (`52,8K`), `d4.s0102` `11` bước (`74,4K`), `s0116` `38` bước (`382K`), `s0105` `51` bước (`525K`, lưu DB `2/5` phiếu) |

- **Ngân sách token thực tế sau `smoke_3tier`:** `114.496.192 / 150.000.000` (`76,33%`), còn lại **`35.503.808`**.

## 4. `4` vấn đề còn mở phát hiện từ `smoke_3tier` (`235f225`)

1. **Dương tính giả `cyclic_repeat` (`25/65` bản ghi, `micro_visual=0`):** điều kiện `hist_age >= 2 and hist_min <= 1.2` trong `helper/png_grid.py` đánh dấu cả việc chuyển tab bình thường (`Phiếu chi ↔ Quy chế PDF` ở `s0105`) và sửa số lương nhỏ (`s0101`, `diff=0.39%`, `roi=13.83%`) là lặp vòng, ép `v-pro` chạy quá nhiều bước (`31/49` ở `s0105`, `24/37` ở `s0116`).
2. **Giải nén PNG thật chậm (`overlay_ms`):** trung vị `891ms` (`min=453ms`, `p95=1.406ms`, `max=1.703ms`), cao hơn `~12×` so với benchmark tổng hợp `72,5ms` vì PNG Chromium dùng nhiều filter `Up`/`Paeth`/`Sub` mà `_unfilter_scanlines` đang chạy vòng lặp Python thuần (`>92%` thời gian).
3. **Thông tin cửa sổ `x11_gui` rỗng `9/9` lần:** `xdotool getactivewindow 2>/dev/null || true` nuốt lỗi trong container và code vẫn ghi dict rỗng `{'window_id': '', 'window_name': '', 'geometry': ''}`.
4. **Va chạm thư mục lưu trace:** `_resolve_gui_trace_dir` dùng `logs_dir.name`, mà Harbor đặt cả `4` bài là `agent` nên ghi đè ảnh và trộn chung `trace.jsonl` vào `_gui_trace/agent/`.

## 5. Lưu ý vận hành

- Chạy `-n 2` hoặc `-n 3` ổn định hơn `-n 6` với cổng API và RAM Docker hiện tại.
- Khi dừng ngang `track2 batch` và xóa container cũ, luôn chạy `docker network prune -f` trước khi `resume`.
- Không đưa `kit/.env.team`, `kit/jobs/` hay `batch_*.zip` lên Git.
