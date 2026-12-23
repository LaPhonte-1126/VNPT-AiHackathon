# So sánh Baseline (`terminus-2`) và Harness Hiện Tại (`vnpt_agent v4.2.0`)

Tài liệu này tóm tắt những chỉnh sửa cụ thể giữa baseline mặc định của ban tổ chức (`terminus-2` chạy `v-swift`) với phiên bản hiện tại đang chạy (`kit/vnpt_agent/agent_v4.py`, bản `4.2.0`), kèm nguyên nhân thực tế dẫn đến từng thay đổi.

## 1. Bảng so sánh tổng quan

| Hạng mục | Baseline (`terminus-2`) | Hiện tại (`vnpt_agent v4.2.0`) | Lý do thay đổi |
| :--- | :--- | :--- | :--- |
| Cách gọi công cụ | Sinh khối văn bản/lệnh bash tự do | Native OpenAI `tool_calls` có kiểm tra tham số bắt buộc và JSON hợp lệ | Tránh lỗi cắt cụt lệnh hoặc parse sai khi sinh script dài |
| Chạy nhiều công cụ cùng lượt | Tuần tự từng lệnh | `parallel_tool_calls=True` + `run_parallel` (tối đa 4 lệnh độc lập, tự giới hạn theo CPU/RAM) | Giảm số lượt gọi LLM ở pha đọc dữ liệu (`b0002` trước bản `4.2.0` phải gọi lẻ `read_file` tới 19–22 lượt/bài) |
| Đọc tệp đa định dạng | Chỉ dùng bash (`cat`, tự cài `tesseract` khi gặp ảnh) | Một công cụ `read_file` thống nhất cho text, JSON, CSV, XML, `.docx`, `.xlsx`/`.xls`, `.pdf` (tự chuyển ảnh OCR khi scan/timeout), và ảnh | Baseline kẹt 20 bước cài `tesseract` ở `d4`; thực tế 100 bài có 403 `.pdf`, 138 `.png`, 29 `.xlsx`, 16 `.xml`, 14 `.docx` |
| Bộ tiện ích dùng lại | Agent tự viết lại code xử lý mỗi bài | Tự cài `/tmp/vnpt_kit.py` một lần mỗi container (`0` token gọi thêm) | Giảm lỗi encoding tiếng Việt, công thức Excel chưa tính sẵn, cookie/CSRF web và rút ngắn số bước |
| Quản lý ngữ cảnh | Cắt/nối dài lịch sử khiến context phình sát trần `64K` (`776K` token trên 1 bài `d3`) | Đẩy output dài hơn `8KB` ra `/tmp/cmd_out_*.txt`, ghim quy chế bằng `pin_fact(key)`, nén lịch sử 4 tầng và gắn chỉ mục trạng thái `WorkspaceIndex` | Giữ prompt ổn định khoảng `11K–21K`/bước và không làm mất điều khoản quan trọng ở giữa/cuối tài liệu |
| Bảo toàn dữ liệu gốc (`g.gate`) | Nhắc trong prompt | Kiểm tra SHA-256 trước khi `finish` và chặn trực tiếp `write_file`/`edit_file` vào `/app/files`, `/app/du_lieu_cu`, `/app/backup` | Chốt chấm `g.gate` đánh rớt nếu sửa hoặc xóa nhầm dữ liệu gốc |
| Chống treo và gửi trùng | Không có | Khóa cứng PDF bị timeout để chuyển OCR, dùng chung bộ kiểm tra an toàn cho `run_bash`/`run_parallel`/`start_job`, tạo dấu vân tay HTTP chặn gửi trùng `POST`/`PUT`/`PATCH`/`DELETE` | Tránh treo lặp ở `pdftotext` (`d1.nhap-kho-theo-giao-hang.s0105` từng mất `1.729s`) và tránh gửi lặp giao dịch |
| Giao diện GUI | Không có công cụ riêng | `gui_desktop` (`gui.local:8000`) và `x11_gui` (`DISPLAY=:99`) kèm phát hiện màn hình đứng yên | Bao phủ 11 bài HTTP GUI (khớp schema `"type"`, `scroll` chỉ nhận `x,y,dy`, `key` nhận mảng `keys`) và 12 bài X11 |
| Định tuyến và thời gian chờ LLM | Gọi `v-swift` cố định | Mặc định `v-pro` (vì hạn mức `150M` token tính đồng hạng cả 3 mô hình) với `reasoning_effort` thích ứng (`low` mặc định, nâng `medium` ở bước 1 / sau lỗi / rà soát `finish`), timeout `55s` kèm dự phòng 1 lượt sang `v-swift` | Vừa tận dụng độ chính xác của `v-pro`, vừa giảm độ trễ `10,43s`/bước và tránh chết `AgentTimeoutError` ở trần `600s` |
| Tác vụ nền | Không có | `start_job` / `check_jobs` / `kill_job` kiểm tra cgroup v2 CPU/RAM trước khi chạy, tự báo kết quả vào bước tiếp theo và dọn nhóm tiến trình khi kết thúc | Chạy OCR/LibreOffice nặng không chặn luồng chính và không để tiến trình con mồ côi |

## 2. Chi tiết các thay đổi chính và lý do

### 2.1. `read_file` thống nhất và `/tmp/vnpt_kit.py`
- **Vấn đề ở baseline:** mỗi bài toán xử lý file lại tự viết lại đoạn code đọc CSV/Excel/DOCX hoặc loay hoay cài OCR; riêng bài `d4.tong-tien-hoa-don.s0008` mất 20 bước chỉ để cài `tesseract`.
- **Cách giải quyết:**
  - `read_file` hỗ trợ `query` (tìm đúng dòng/ô), `sheet` (Excel), `page_start`/`page_end` (PDF kèm tổng số trang từ `pdfinfo`), và `summarize=true` (gọi `v-swift` tóm tắt chia đoạn tối đa `4×24.000` ký tự có cache thay vì cắt thô theo ký tự đầu).
  - `/tmp/vnpt_kit.py` cung cấp sẵn `read_table`, `read_docx` (dùng stdlib không cần cài thêm gói), `write_xlsx`/`recalc_xlsx` (chạy LibreOffice trong thư mục tạm và thay tệp nguyên tử), `write_csv` (UTF-8 không BOM, tự bỏ dòng trống cuối), `parse_vn_date`, `parse_vn_number`, `normalize_nfc`, `http_forms`, `extract_tables`, `HttpSession(cookie=None)` và `http_get`.
  - Khi thêm hoặc sửa hàm trong `/tmp/vnpt_kit.py`, tài liệu mô tả và kiểu trả về (`(status, text)` / `(status, data)`) được đồng bộ trực tiếp vào `SYSTEM_PROMPT_V4` để tránh agent gọi sai API (lỗi từng gặp trên `d1.dieu-chinh-ton-kho`).

### 2.2. Nén ngữ cảnh và `WorkspaceIndex`
- **Vấn đề ở baseline:** ở `d3.chuyen-du-lieu-cu.s0004`, context phình sát `64K` token/bước và ngốn `776.563` token chỉ cho 1 bài.
- **Cách giải quyết:**
  - Output dài hơn `8KB` được ghi ra `/tmp/cmd_out_<n>.txt`; harness chặn gọi `cat` đọc ngược cả tệp và nhắc dùng `read_file` kèm `query`/`start_line`.
  - `pin_fact(key, fact)` đánh dấu bất biến (tối đa `1.200` ký tự/mục, tự thay bản cũ khi trùng `key`, báo rõ nếu bị cắt).
  - Nén cả `tool_calls` cũ của assistant lẫn kết quả `tool` cũ, chỉ giữ `1` ảnh gần nhất; phần giữ lại của lệnh lỗi ưu tiên dòng cuối (traceback), còn tài liệu quy chế và xác nhận ghi dữ liệu giữ đầu, cuối và các dòng quan trọng có từ khóa nghiệp vụ ở cả nửa đầu lẫn nửa cuối vùng giữa.
  - `WorkspaceIndex` (tối đa `700` ký tự, gắn tạm khi gửi đi) tự liệt kê tệp đã tạo/sửa, tệp overflow, khóa `pin_fact`, thao tác ghi đã chạy và 3 tọa độ click GUI gần nhất.

### 2.3. Rào an toàn dùng chung và vùng chốt kết quả
- **Vấn đề thực tế gặp trong `b0001` và `b0002`:**
  - Lệnh `pdftotext`/`pypdf` treo nhiều lần trên cùng một file PDF (`rc=124`).
  - Lệnh `curl` trả `exit_code=0` nhưng nội dung là JSON lỗi (`"Không có thao tác này"`) hoặc trang HTML lỗi/đăng nhập, khiến agent dò mù hàng chục bước.
  - Một số bài gọi `POST` bị timeout rồi gửi lại làm trùng dữ liệu.
- **Cách giải quyết:**
  - Gom kiểm tra an toàn vào một hàm chung `_check_bash_guards` dùng cho cả `run_bash`, `run_parallel` và `start_job`.
  - Mở rộng dấu vân tay chống gửi trùng `_mutation_fingerprint_v4` cho cả `curl` lẫn Python (`requests.post/put/patch/delete`, `post_form`, `post_json`, `method='POST'`). Nếu lệnh ghi bị timeout (`rc=124`), chặn gửi lại cho tới khi chạy `GET` kiểm tra trạng thái.
  - Vùng chốt kết quả (`480s` hoặc bước `58`) ép `timeout_sec <= 10s` và nhắc agent gọi `finish` ngay để không vượt trần cứng `600s`.
  - Trước khi kết thúc, `finish` tự kiểm tra SHA-256 dữ liệu gốc, CSV có dòng trống cuối không, XLSX còn ô công thức chưa tính sẵn (`cache=None`) không, và còn tác vụ nền nào đang chạy không.

### 2.4. Tối ưu tốc độ ở bản `4.2.0`
- **Số đo từ 28 bài `b0002` trước bản `4.2.0`:**
  - Khởi tạo container chỉ mất `12,0s`, nhưng vòng lặp agent mất trung bình `478,8s` (`42,6` bước/bài), nên chỉ `55%` bài kịp gọi `finish` trước trần mềm `540s`.
  - Hai nguyên nhân chính là cờ `"parallel_tool_calls": False` ép agent gọi từng công cụ lẻ (`read_file` tới 19–22 lượt ở bài `d2.duyet-thanh-toan-ncc`) và `reasoning_effort="medium"` bật ở mọi bước `v-pro` (`10,43s`/bước, p90 `24,98s`, `8` lượt timeout `75s`).
  - Tài nguyên Docker lúc chạy `3` bài `d2` song song chỉ dùng khoảng `65 MB` RAM / `7,61 GiB` và `~12%` CPU.
- **Chỉnh sửa ở bản `4.2.0`:**
  - Bật `parallel_tool_calls=True` để agent gọi nhiều `read_file` độc lập trong cùng 1 lượt LLM.
  - Chuyển `reasoning_effort` sang thích ứng: mặc định `low`, chỉ nâng `medium` ở bước đầu, sau lỗi, khi `escalate_next` hoặc lúc rà soát `finish`.
  - Hạ ngưỡng chờ LLM đơn lẻ từ `75s` xuống `55s` (nếu còn ít nhất `55s` trước mốc `540s` thì dự phòng 1 lượt sang `v-swift` tối đa `40s`).
  - Kẹp giá trị `dy=0` thành `-3` khi cuộn màn hình ở `gui_desktop` (tránh lỗi HTTP 400).
  - Tăng `n_concurrent_trials` lên `6` trong cả `config.json` lẫn `lock.json`.

## 3. So sánh số liệu thực tế

| Lượt chạy | Tốc độ trung bình | Token / 100 bài (dự phóng) | Điểm / Trạng thái nổi bật |
| :--- | :--- | :--- | :--- |
| Baseline `terminus-2` (`v-swift`, mẫu `d1–d4`) | ~`174–315s` (bài `d1` timeout `655s`) | ~`61,9M` (`41,2%` hạn mức `150M`) | Lỗi HTTP 429 ×2 ở `-n 2`, kẹt cài `tesseract` ở `d4`, `d3` ngốn `776K` token |
| `vnpt_agent v2.7` (6 bài mẫu, `-n 2`) | `123,3s` | ~`27,0M` (`18,0%` hạn mức `150M`) | `0` ngoại lệ, `6/6` đạt chốt an toàn `g.gate`, `d2`/`d4`/`d6` đạt `1.0` |
| `vnpt_agent v4.1.0` (`b0002`, 28 bài `d1–d2`, `v-pro`, `-n 3`) | `506,0s` (giai đoạn `d1–d2` nặng) | ~`50,2M` (`33,5%` hạn mức `150M`) | `0` lỗi 429; `d2.cong-theo-thang.s0101` giảm từ `65` bước/`900K` (`b0001` `v-swift`) xuống `21` bước/`228K` |
| `vnpt_agent v4.2.0` (`b0002`, `v-pro`, `-n 6`) | Đang chạy kiểm chứng | Đang đo thực tế | Bật `parallel_tool_calls=True`, `reasoning_effort` thích ứng và `6` luồng song song |

## 4. Lưu ý vận hành quan trọng
- Khi dừng ngang `track2 batch` và xóa container cũ, luôn chạy kèm `docker network prune -f` trước khi `resume` để tránh lỗi cạn dải mạng bridge của Docker.
- Nếu đổi `n_concurrent_trials` cho một job đang tồn tại, phải cập nhật đồng bộ ở cả `jobs/<id>/config.json` lẫn `jobs/<id>/lock.json`.
- Không đưa `kit/.env.team` hay thư mục `kit/jobs/` lên Git.
