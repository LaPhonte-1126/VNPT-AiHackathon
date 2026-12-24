# So sánh Baseline (`terminus-2`) và Harness Hiện Tại (`kit/vnpt_agent/`)

Tài liệu này tóm tắt những chỉnh sửa cụ thể giữa baseline mặc định của ban tổ chức (`terminus-2` chạy `v-swift`) với bộ harness duy nhất hiện tại (`kit/vnpt_agent/` kèm thư mục phụ `kit/vnpt_agent/helper/`), kèm nguyên nhân thực tế từ các lượt chạy Docker (`b0001`–`b0005`).

## 1. Bảng so sánh tổng quan

| Hạng mục | Baseline (`terminus-2`) | Hiện tại (`kit/vnpt_agent/`) | Lý do thay đổi |
| :--- | :--- | :--- | :--- |
| Cấu trúc mã nguồn | Không áp dụng | 1 bộ tệp không đánh số phiên bản (`agent.py`, `helpers.py`, `tools.py`, `trajectory.py`) + các mô-đun phụ gọn trong `helper/` | Tách ngắn tệp chính, dễ bảo trì, không phá vỡ import cũ |
| Cách gọi công cụ | Sinh khối văn bản/lệnh bash tự do | Native OpenAI `tool_calls` kiểm tra JSON và tham số bắt buộc; **tự ẩn `gui_desktop`/`x11_gui`** khi probe báo không có GUI | Tránh cắt cụt lệnh và bỏ 14 lượt gọi GUI thừa từng gặp ở `b0005` |
| Chạy nhiều công cụ cùng lượt | Tuần tự từng lệnh | `parallel_tool_calls=True` + `run_parallel` (tối đa 4 lệnh độc lập, có chặn lặp và ghi tràn `/tmp/cmd_out_*.txt`) | Giảm số lượt LLM ở pha đọc dữ liệu |
| Đọc tệp và tiền xử lý | Chỉ dùng bash (`cat`, tự cài `tesseract`) | Tiền xử lý cấu trúc tệp đầu bài (`FILE_SCHEMA=` có trần 4s) + `read_file` thống nhất cho text, JSON, CSV, XML, `.docx`, `.xlsx`/`.xls`, `.pdf` (tự OCR) và ảnh | Giảm lượt mở dò ban đầu; bao phủ 403 `.pdf`, 138 `.png`, 29 `.xlsx`, 16 `.xml`, 14 `.docx` |
| Bộ tiện ích dùng lại | Agent tự viết lại code mỗi bài | `/tmp/vnpt_kit.py` (thuần stdlib: đọc/ghi Excel, DOCX, XML, CSV, PDF, HTTP session phân trang + hàm gọi tắt `get_json`/`post_json`/`post_form`/`read_file`) | Tránh `ModuleNotFoundError` và `AttributeError` khi container không có internet |
| Quản lý ngữ cảnh & lịch sử | Cắt/nối khiến context phình sát `64K` (`776K` token trên `d3`) | `SYSTEM_PROMPT` rút còn 2.117 ký tự; `_build_windowed_messages` giữ prefix cache tĩnh ở `[0]–[2]`; `pin_fact(key, fact, delete)` bất biến (có nhắc tự động nếu tệp >1.200 ký tự chưa ghim); lưu lịch sử bước cũ tại `/tmp/vnpt_ws/transcript.jsonl` (trần 8.000 ký tự/lệnh, tìm kiếm dòng dài cắt cửa sổ `±180` ký tự) | Giữ prompt ổn định, không mất quy chế khi nén lịch sử và tự tra lại bước cũ chính xác |
| Bảo toàn dữ liệu gốc (`g.gate`) | Nhắc trong prompt | Kiểm tra SHA-256 trước `finish` và chặn trực tiếp `write_file`/`edit_file` vào `/app/files`, `/app/du_lieu_cu`, `/app/backup` | Chốt chấm `g.gate` đánh rớt nếu sửa/xóa nhầm dữ liệu gốc |
| Chống treo và gửi trùng | Không có | Khóa cứng PDF timeout chuyển OCR; `_check_bash_guards` dùng chung cho `run_bash`/`run_parallel`/`start_job`; xóa `recent_sigs` khi `write_file`/`edit_file` sửa tệp | Tránh treo lặp `pdftotext`, gửi trùng `POST` và chặn lặp nhầm sau khi đã sửa script |
| Giao diện GUI | Không có công cụ riêng | `gui_desktop` (`gui.local:8000`) và `x11_gui` (`DISPLAY=:99`) hỗ trợ gom lô `actions` và phát hiện đứng yên | Khớp schema 11 bài HTTP GUI (`"type"`, `scroll` chỉ nhận `x,y,dy`, `key` nhận `keys`) và 12 bài X11 |
| Định tuyến mô hình | Cố định `v-swift` | Mặc định `VNPT_ROUTE_MODE=balanced` (`v-swift` nhanh hơn ~35–42%, tự nâng `v-pro` ở bài phức tạp, khi lỗi lặp, ảnh hoặc rà soát `finish`), kèm dự phòng 2 tầng khi LLM timeout | Đủ tốc độ hoàn tất dưới trần `540s` trong khi vẫn giữ bước suy luận sâu đúng chỗ |
| Tác vụ nền | Không có | `start_job`/`check_jobs`/`kill_job` kiểm tra cgroup v2 CPU/RAM; báo đủ mọi job vừa xong (không cắt `events[:4]`), luôn đính `log=/tmp/vnpt_jobs/j*.out` cả khi `rc=0`, đọc live `tail` khi đang chạy và tự ẩn job cũ đã xong >4 lượt | OCR/LibreOffice không chặn luồng chính, luôn lục lại được log đầy đủ và không làm rối prompt |

## 2. Cấu trúc mô-đun hiện tại (`kit/vnpt_agent/`)
- `agent.py` (2.075 dòng): lớp điều phối `VNPTBuilderAgent`.
- `helpers.py` (24 dòng): lớp chuyển tiếp tương thích ngược trỏ vào `helper/`.
- `tools.py` (302 dòng): schema công cụ và `SYSTEM_PROMPT` gọn (2.117 ký tự).
- `trajectory.py` (91 dòng): ghi `trajectory.json` chuẩn ATIF-v1.8.
- `helper/`: gồm `config.py`, `compaction.py`, `probe.py`, `guards.py`, `workspace.py`, `container_kit.py`, `inspectors.py`.

## 3. So sánh số liệu thực tế

| Lượt chạy | Tốc độ trung bình | Token / 100 bài | Điểm / Trạng thái nổi bật |
| :--- | :--- | :--- | :--- |
| Baseline `terminus-2` (`v-swift`, mẫu `d1–d4`) | ~`174–315s` (`d1` timeout `655s`) | Dự phóng ~`61,9M` | Lỗi HTTP 429 ×2 ở `-n 2`, kẹt cài `tesseract`, `d3` ngốn `776K` token |
| `b0002` (`v-pro`, 100/100, `-n 3`) | `437,7s` | `35,87M` (`23,9%` hạn mức `150M`) | Điểm thật BTC **`47,3 / 100`**, `finish=56/100`, `err=0`, `protected_changed=0` |
| `smoke_balanced` (`balanced`, 3 bài khó) | `482,0s` (`v-swift` p50 `6,96s` vs `v-pro` `12,09s`) | Giảm `pt_p50_max` `10,3K → 8,3K` | `finish=2/3` (cả 3 đều `finish=False` ở `b0002`) |
| `b0005` (`38eaaf6`, dừng sớm `n=4`) | `449,2s` | `avg_tok=502K` | Hết `ModuleNotFoundError`/`exit_code=124`; lộ 4 lỗi hệ thống đã sửa ở `7245a37`–`774024d` |

## 4. Thay đổi mới nhất chưa kiểm chứng trên Docker
Các commit `687563a`, `ac14e5c`, `8d9ed35`, `8fe84c2`, `774024d` đã vượt qua toàn bộ kiểm tra offline (`src\test_vnpt_agent.py` và `smoke_all_fixes.py`), nhưng **chưa chạy lại trên Docker** để đo số liệu thật sau sửa.

## 5. Lưu ý vận hành
- Chạy `-n 3` ổn định hơn `-n 6` với cổng API VNPT hiện tại.
- Khi dừng ngang `track2 batch` và xóa container cũ, luôn chạy kèm `docker network prune -f` trước khi `resume`.
- Không đưa `kit/.env.team`, `kit/jobs/` hay `batch_*.zip` lên Git.
