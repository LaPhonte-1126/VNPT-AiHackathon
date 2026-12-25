# So sánh Baseline (`terminus-2`) và Harness Hiện Tại (`kit/vnpt_agent/`)

Tài liệu này tóm tắt ngắn gọn các thay đổi từ baseline mặc định của ban tổ chức (`terminus-2` chạy `v-swift`) đến bộ harness hiện tại (`kit/vnpt_agent/` trên nền commit `d1e196e` — Wave 7, cộng đợt tái cấu trúc Wave 8 & vá mã hóa/tầm nhìn chưa commit trên `main`, ngày 26/12/2026; kế thừa ý tưởng từ nhánh `wave8-work`, `192a90b`) và cách harness hoạt động.

## 1. Cách harness hoạt động (luồng chính)

1. **Khởi tạo & dò môi trường (`probe.py`, `skills.py`, `tools.py`):** quét cấu trúc file đầu bài (`FILE_SCHEMA=`), dò dịch vụ/API trong container (`ENV_PROBE_CMD` qua các cổng `8080, 80, 8000, 3000, 5000`), phân loại đúng bề mặt (`biz_only`, `pure_cli`, `x11`, `gui_api`), rồi chỉ cấp tool và hướng dẫn tĩnh tương ứng để giữ cố định prefix cache.
2. **Nhịp giải bài 3 pha:** (1) gom đọc file / OCR ảnh song song (`read_file`, `extract_vision`) → (2) viết 1 script Python tính & kiểm tra toàn bộ dữ liệu (`/tmp/work/plan.json`, với bài nhiều mục có thể ghi `/tmp/work/checklist.json` mặc định `pending`) → (3) thực thi ghi thật (HTTP/API hoặc GUI) và read-back kiểm chứng sớm trước mốc mềm `540s`.
3. **Quản lý ngữ cảnh & lỗi (`context_manager.py`, `compaction.py`, `controller.py`):** tách riêng số đo `raw` vs `sent`, đóng băng mốc nén theo epoch để tránh phá KV-cache mỗi lượt, đẩy output dài (`extract_vision > 8KB`, tool output cũ `> 4.5KB`) ra đĩa `/tmp/work/`, giới hạn khôi phục nguyên văn `read_file_cache` tối đa `1` lần/file, dùng `compact_with_budget` khi tràn ngữ cảnh, đồng thời **giữ lại chữ ký lỗi gần đây** (`[LỖI GIỮ LẠI]`, `[LỖI GẦN ĐÂY]`) để model không lặp lại tham số sai sau khi nén.
4. **An toàn thao tác & định tuyến mô hình (`guards.py`, `gui_driver.py`, `png_grid.py`):** chặn ghi vào dữ liệu gốc, chặn mềm 1 lần khi chạy lại đúng hash script `exec_python` đã ghi HTTP `2xx`, kiểm soát độ trễ thực (`timed_out=True`) và ghi `latency_tracker` cả lượt timeout fallback, tự nâng `v-swift -> v-pro` khi gặp kẹt vòng lặp (đã chuẩn hóa `_obs_hash` bỏ header `nbytes` biến động). Chống thoái lui đầu ra: `_snap_out` / `_check_out` kèm bản `.bak` khi ghi đè JSON rỗng, tự gieo `/tmp/work/cache/http_base_url.txt` từ `api_map`, `CookieDict.get_dict()`, `HttpSession` nhận `HttpSession`/`dict`/`CookieJar`, `http_post_json` / `http_get_json` (giữ nguyên thứ tự tham số vị trí `timeout`), cảnh báo khi `parse_json=True` nhận HTML/text. Đếm `writes.jsonl` toàn cục (`_build_writes_stat_py` tách riêng `DELTA_2XX` và `DELTA_ERR`), không chặn oan `biz_only` chỉ đọc (`_instruction_implies_system_write`). Trên GUI, vẽ lưới tọa độ host-side thuần Pillow, dò đổi màn hình 3 tầng + `Abort-on-Surprise`.
5. **Kiểm chứng trước khi `finish` (`verifier.py`, `verifier_exec.py`, `runtime.py`):** kiểm tự động 100% file đầu ra trong `/app/output/*` (0 token LLM), đối chiếu `/tmp/work/checklist.json` bắt `UNVERIFIED_CLAIM`, kiểm kênh ghi đúng theo bề mặt (`biz_only` báo `WRITES_LOG=0` là `BLOCKER`; `gui_api`/`x11` báo `GUI_WRITES_OBSERVED`; `pure_cli` bỏ qua), và chạy Red-Team verifier không lịch sử khi còn đủ thời gian (`min_rem = max(75s, 3 * t_step)`). Quy tắc chống suy đoán cấm điền tạm dữ liệu khi chưa xác minh hoặc sát giờ.
6. **OCR & mã hóa tiếng Việt (`vision.py`, `vn_encoding.py`, `inspectors.py`):** tách OCR ảnh/PDF sang `helper/vision.py` (`high_precision=True` thêm `-png -r 200`, nâng cấp `v-swift -> v-pro` ở `max_dim=1800`, giữ mã thoát thật `pdftoppm` và cảnh báo khi kết xuất thiếu trang) kèm lời nhắc chống tự sửa dấu thanh (`[nghi ngờ dấu]`); `decode_vn_bytes` ưu tiên UTF-8 trước `cp1258`, `allow_unicode=False` sau khi UTF-8 thất bại để không làm hỏng Unicode Latin-1 như `"bé"`, `"cá"`... (và `inspectors.py` tránh `cp1258` phá byte TCVN3 trước khi chuyển mã), chấm điểm chính tả phân biệt TCVN3/VNI, rà soát tên riêng lệch dấu (`strip_vn_accents`/`match_vn_entity`, vd. `"Phạm Đinh Mươi"` vs `"Phạm Đình Mười"`).

## 2. So sánh tổng quan với baseline

| Hạng mục | Baseline (`terminus-2`) | Hiện tại (`kit/vnpt_agent/`, `d1e196e` + Wave 8) | Tác động chính |
| :--- | :--- | :--- | :--- |
| Cấu trúc | Khối lệnh bash tự do | `1` harness không đánh số phiên bản (`agent.py` + `17` mô-đun + `__init__.py` = `18` tệp trong `helper/`), OCR tách riêng `vision.py` | Gom chung 1 luồng điều phối, không phân mảnh `v2`/`v3`; `agent.py` gọn hơn |
| Tool & prompt | Một bộ cố định | Native `tool_calls` + lọc tool/skill theo `4` bề mặt, prefix cache tĩnh | Tránh gọi nhầm tool, giảm token cố định mỗi bước |
| Xử lý file & OCR | Bash thủ công | `read_file` thống nhất (text, JSON, CSV, XML, `.docx`, `.xlsx`, `.pdf`, ảnh) + `/tmp/vnpt_kit.py` + `extract_vision` song song, OCR `high_precision` (`-png -r 200`, `v-pro` ở `max_dim=1800`) | Chạy tốt trong container offline; tránh nhồi OCR dài vào ngữ cảnh; cảnh báo khi PDF kết xuất thiếu trang |
| Mã hóa tiếng Việt | Dễ nạp sai `cp1258`/TCVN3 | `decode_vn_bytes` ưu tiên UTF-8 trước `cp1258`, giữ Unicode Latin-1 (`"bé"`, `"cá"`), chấm điểm chính tả phân biệt TCVN3/VNI, `match_vn_entity` bắt tên riêng lệch dấu | Không làm hỏng dữ liệu tiếng Việt và bắt đúng lỗi gõ dấu tên riêng |
| Quản lý ngữ cảnh | Phình sát `64K` (`d3` tốn `776K` tok) | `ContextBudget` tách `raw`/`sent`, nén epoch-frozen, spill ra `/tmp/work/`, cap khôi phục `read_file_cache` `1` lần/file, `compact_with_budget`, giữ chữ ký lỗi | Chặn phình prompt lặp lại (`over12k`, `rst=6–12`) và giảm vỡ cache |
| Xác minh & ghi DB | Tự tin báo xong dù thiếu ghi | `_is_output_write_call` cho mọi `/app/output/*`, đếm `writes.jsonl` toàn cục (`DELTA_2XX`/`DELTA_ERR`), không chặn oan `biz_only` chỉ đọc, Red-Team theo bề mặt, checklist mặc định `FAIL` | Chặn `finish` giả khi chưa ghi DB thật mà không chặn nhầm bài chỉ đọc |
| Chống lặp & idempotency | Dễ kẹt hoặc gửi trùng | `ProgressTracker` bỏ header `nbytes`, bỏ cảnh báo HTTP/DB giả trên `pure_cli`, idempotency guard cho `exec_python` | Phát hiện kẹt thật, tránh gửi POST trùng khi retry |
| Giao diện GUI | Không có công cụ riêng | `gui_desktop` (`gui.local:8000`) & `x11_gui` (`DISPLAY=:99`), `png_grid.py` thuần Pillow, `coerce_gui_actions`, combo-safe `blocked_gui_keys`, `scroll_stitch` hỗ trợ `scroll_dir`, `Abort-on-Surprise` dùng PNG gốc | Khắc phục lỗi mất lưới, lỗi JSON `actions` dạng string, cuộn sai chiều và chữ thập đỏ ma |
| Định tuyến mô hình | Cố định `v-swift` | `VNPT_ROUTE_MODE=balanced` (phối hợp `v-swift`, `v-flash`, `v-pro`), ghi cả lượt timeout fallback | Cân bằng tốc độ dưới trần `540s` và chất lượng suy luận |

## 3. Cấu trúc tệp `kit/vnpt_agent/`

- `agent.py` (`4.881` dòng): lớp điều phối `VNPTBuilderAgent`.
- `tools.py` (`390` dòng): schema công cụ và `build_system_prompt` (kèm nhịp 3 pha và quy tắc chống suy đoán).
- `trajectory.py` (`94` dòng): ghi `trajectory.json` chuẩn ATIF-v1.8.
- `helpers.py` (`24` dòng): lớp chuyển tiếp tương thích ngược trỏ vào `helper/`.
- `helper/` (`17` mô-đun + `__init__.py` = `18` tệp): `config.py` (`77`), `compaction.py` (`345`), `context_manager.py` (`669`), `controller.py` (`289`), `container_kit.py` (`2.199`), `guards.py` (`420`), `gui_driver.py` (`645`), `inspectors.py` (`462`), `png_grid.py` (`658`), `probe.py` (`399`), `runtime.py` (`228`), `skills.py` (`124`), `verifier.py` (`173`), `verifier_exec.py` (`291`), `vision.py` (`376` — tách từ `agent.py`, `-png -r 200` khi `high_precision=True`, nâng cấp `v-swift -> v-pro` ở `max_dim=1800`, giữ mã thoát thật `pdftoppm` và cảnh báo khi kết xuất thiếu trang), `vn_encoding.py` (`313` — chấm điểm chính tả TCVN3/VNI, `decode_vn_bytes` ưu tiên UTF-8 trước `cp1258`, `allow_unicode=False` sau khi UTF-8 thất bại để không làm hỏng Unicode Latin-1 như `"bé"`, `strip_vn_accents`/`match_vn_entity` phát hiện lệch dấu tên riêng), `workspace.py` (`272`).
- `src/`: thêm `job_metrics.py` (hàm dùng chung đọc cấu trúc phẳng/lồng, thời gian agent thực, lọc lỗi JSON thật); đồng bộ `monitor_batch.py`, `smoke_eval.py`, `audit_job.py`, `compare_jobs.py`.

## 4. Kết quả thực tế qua các mốc chính

| Lượt chạy | Quy mô / Commit | Hoàn tất (`fin`) | Token / Thời gian | Ghi chú nổi bật |
| :--- | :--- | :--- | :--- | :--- |
| Baseline `terminus-2` (`v-swift`) | Mẫu `d1–d4` | — | Dự phóng `~61,9M / 100` | `429` ×2 ở `-n 2`, `d3` ngốn `776K` token |
| `b0002` (`v-pro`) | `100/100`, `-n 3` | `56/100` | `35,87M` / TB `437,7s` | Điểm portal gần nhất: **`47,3 / 100`**, `protected_changed=0` |
| `smoke_gui_fix7` (`a26422a`) | `x11` + `biz_only` | `2/2` | `384K` (`d2`), `1,05M` (`d5`) | `d2.duyet-chi-quy.s0101` khớp **5/5 DB + `answer.json`** |
| `smoke_fix8` (`750fb62`) | `pure_cli` + `biz_only` | `2/2` | `142K` (`d3`), `582K` (`d5`) | `d3.s0100` giảm `59%` bước / `76%` tok; `d5.s0100` giảm `35%` bước / `45%` tok |
| `b0009` (`750fb62`, dừng sớm) | `23/100`, `-n 3` | `16/23` | `9,44M` (dự phóng `~41M / 100`) | Máy ngủ ~96 phút gây 3 timeout `d2`; `9/17` `d1` `db_diff n=0`; `over12k=37,7%`, `rst=6–12` → cơ sở cho Wave 1 & Wave 2 |
| `dev_wave7` (`d1e196e`) | `6` canary | `6/6 rc=0` | `over12k=9,7% (18/185)` | `0` HTTP 429; `d2.gui` 5/5 đúng (`296K`, `fin=Y`); `d4.xem-bao-cao` 3/3 đúng (`218K`); `d1.gui` (`256K`, `fin=Y`) |
| `probe_arch_examples` (`d1e196e`) | `3` bài mẫu (`-n 3`) | `2/3`, `err=0` | TB `360,6s`, `23,0` bước, `216.644` tok | `attr=3` (`d1`: `R=0,25`, `d3`: `R=1,0`/`359K`/`30` bước/`fin=False`, `d4`: `R=1,0`/`75K`) |
| `verify_arch_examples` (giữa đợt refactor) | `3` bài mẫu (`-n 3`) | `2/3`, `err=0` | TB `372,1s`, `19,7` bước, `173.890` tok (`-19,7%`) | `attr=0` (`d4`: `R=1,0`/`61K`, `d1`: `R=0,25`/`242K`, `d3`: lộ lỗi `cp1258`/VNI regex `R=0,4125` trước khi vá `decode_vn_bytes`) |
| `verify_d3_final2` (bản cuối, `d3.chuyen-du-lieu-cu.s0004`) | `d1e196e` + Wave 8 | `fin=True` | `17` bước (`-43%`), `392,0s` (`-27%`), `165.490` tok (`-54%` so với `probe_arch_examples`) | **`R=1,0` (`F=1, G=1, P=1`)**; `over12k=4/17`, `0` lỗi (`attr/mod/fnf/r429=0`), chữ tiếng Việt sạch hoàn toàn |
| `verify_arch_gui` (bản cuối, `d1.gui.s0116` + `d2.gui.s0101`, `-n 2`) | `d1e196e` + Wave 8 | `fin=False` (cả 2 chạm trần mềm `535,6s`/`544,1s`) | Token giảm (`d1`: `256K→231K`, `d2`: `296K→254K`) | `0` exc, `0` lỗi (`attr/mod/fnf/r429=0`), `0/62` `over12k` (`pt_max=8,9K`/`10,7K`); `d2` ra đúng `{"tong_da_duyet": 2800000, "so_phieu_tu_choi": 4}`; `28/31` bước là `v-pro` |
| **Offline sau khi vá thêm 2 lỗi từ Codex (`vn_encoding.py` + `vision.py`)** | AST + `test_vnpt_agent.py` | Đạt toàn bộ | `BENCH_PNG_GRID_3TIER_MS=42,2` (lúc Docker bận) / `23,7–25,5` (máy rảnh) | `AST_OK files=31 errs=0`; `ALL_OFFLINE_CHECKS_PASS`; **chưa có điểm portal mới vượt `b0002=47,3`** |
| `verify_final_examples` (bản định tuyến `select_turn_decision` + fix Codex/Copilot) | `3` bài mẫu (`-n 3`) | `2/3`, `err=0`, **`G=1,000`**, **`P=0,917`** | **`R=0,792`**, `d3`: `9` bước / `83,4K` tok / `191,9s`; `d4`: `11` bước / `76,1K` tok / `174,9s` | `d3` giảm `77%` token và `64%` thời gian so với `probe_arch_examples`; `d1` tăng từ `0,25` → `0,375` (`P=0,75`) |
| `verify_final_gui` (đối chứng `v-swift` trên ảnh GUI) | `d1.gui.s0116` + `d2.gui.s0101` (`-n 2`) | `0/2`, `exc=0` | `d1`: `31` bước / `247K` (`loop=5`); `d2`: `36` bước / `324K` (`+27%`) | Gateway cộng `~10,5s`/lượt cho cả 3 model nên `v-swift` trên ảnh GUI chậm hơn và không kịp ghi `answer.json` → đã chốt `gui_screen_vision` (`v-pro` `effort=low` khi quyết định từ ảnh GUI, `v-swift` cho lượt không ảnh) và siết `llm_cap_for` |

*(Lưu ý: hạn mức được ban tổ chức đặt ở mức **150 triệu token/ngày**, tính chung cho 3 model.)*

## 5. Chưa xác minh & lưu ý vận hành

- Chưa chạy lại full 100 bài batch chính thức nộp cổng sau đợt tái cấu trúc, nên chưa có điểm portal mới vượt `b0002=47,3`.
- `d1.tra-cuu-doanh-so.s0001` vẫn sai nghiệp vụ (`q4` / `R=0,25`, không phải lỗi harness).
- Trên `verify_arch_gui`, cả 2 bài GUI giảm token và `0` lỗi nhưng sát trần mềm `540s` do `28/31` bước gọi `v-pro` (~17–18s/bước) — cần theo dõi độ trễ `v-pro` trên lượt batch lớn.
- `b0010` (`d1e196e`, `6/100` dở) và worktree `VNPT_wt_next` (`wave8-work`, `192a90b`) hiện không còn cần gộp thêm; nhớ chạy `docker network prune -f` sau khi dừng ngang batch để tránh hết dải mạng bridge.
- Gói nộp chính thức (`track2 batch run`) phải chạy liền 1 lượt với key đội trong `kit/.env.team`; tuyệt đối không đưa `kit/.env.*`, `kit/jobs/` hay `batch_*.zip` lên Git.
