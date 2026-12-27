# So sánh baseline và harness hiện tại (`clean-rewrite`)

Tóm tắt các mốc đo thực tế trên bộ 100 bài public. Chi tiết vận hành xem `NOTES.md`.

## 1. Bảng các mốc chính

| Mốc | Kiến trúc / Model | Portal | Ghi chú chính |
| :--- | :--- | :---: | :--- |
| Baseline `terminus-2` | 1 tool bash, `v-swift`, không nén | — | dự phóng `~61.9M`, `d3` `776K` |
| `b0002` | Harness cũ, `98.7% v-pro` | `47.3` | `35.87M`, thiếu gói `50` lần |
| `b0011` | Harness cũ `balanced` (`64.3% v-swift` tắt thinking) | `29.5` | `19.82M`, `exc=5` |
| `b0020` | Harness cũ (`23` tệp, `16.654L`), `balanced` | **`53.4`** | `34.15M` (`v-pro 16.18M`), `22/100` chạm giờ |
| `clean-rewrite` | **`10` tệp phẳng (~`3.200L`, `-81%`), `0` `except Exception`** | chuẩn bị chạy | `VNPT_SWIFT_THINKING=1`, failover `429` chéo pool, `7/8` smoke nặng đạt chuẩn (`3` vượt `ref_codex_100`) |

## 2. Kết quả smoke `clean-rewrite` (đối chiếu dữ liệu gốc & `confirmed_ref/`)

| Bài | Nhóm | Kết quả | So với `ref_codex_100` |
| :--- | :--- | :--- | :--- |
| `d1.nhap-kho-theo-giao-hang.s0105` | `d1` + ảnh | `db=29/29`, `7/7` lệch, `266s` | Vượt (`ref` sót số `210` trên ảnh) |
| `d1.cap-nhat-gia-hang-loat.s0101` | `d1` khó | `db=28/28`, `answer.json` khớp, `8m14s` | Khớp 100% |
| `d1.duyet-phieu-chi-gui.s0104` | HTTP GUI | `db=5/5` (`4/4` dòng), `7m22s` | Khớp 100% |
| `d2.duyet-chi-quy.s0100` | X11 GUI | `db=5/5`, `PC1238-05=THIEU_CHUNG_TU` | Khớp 100% |
| `d3.khoi-phuc-sao-luu.s0105` | `d3` + PDF/ảnh | Đúng cả quyền lẫn chuỗi `goi_01.tar.gz`, `6m36s` | Vượt (`ref` sai cả quyền lẫn chuỗi) |
| `d5.ho-so-du-thau.s0100` | `d5` OCR `24` PDF | `4/4` PDF SHA-256, `answer.json`, `db=2`, `6m21s` | Khớp 100% |
| `d6.cong-tac-phi.s0100` | `d6` + PDF | `db=7`, đúng 3 hồ sơ Kế toán, `124s` | Vượt (`ref` rỗng DB) |
| `d5.doi-chieu-ba-ben.s0101/.s0100` | `d5` đối chiếu | Bắt gốc lặp `v-swift` (`x4–x5`) & `pt=47.9K` | Đang sửa & re-smoke |

## 3. Thay đổi kiến trúc chính so với bản cũ

- **Rút gọn từ gốc:** `23` tệp (`16.654L`) → `10` tệp phẳng (~`3.200L`, `-81%`), **`0` `except Exception`**, bỏ `loop_breaker` cứng và regex kiểm soát đầu ra.
- **Định tuyến & chống `429`:** `balanced` mặc định, `VNPT_SWIFT_THINKING=1` (`v-flash` tắt thinking), `max_tokens=8192` cho `v-pro`/`v-swift`, failover chéo pool `pro↔swift↔flash` kèm `cooldown_until`, OCR song song `Semaphore(2)`.
- **Ngữ cảnh & công cụ:** `skills.py` nạp theo nhu cầu bề mặt, `pin_fact` giữ cố định trong `StateCard` ở cuối prompt (kèm `step`, `remaining_sec`, `recent_actions`, nhắc `writes_2xx=0` khi `<=180s`), `v-flash` lọc đầu ra dài (`>8K`), `kit_py.py` bắt form xác nhận HTML 2 bước khi `POST 200`.
- **Sẵn sàng Vòng 2 Docker:** `pick_models()` không phụ thuộc thứ tự `VNPTAI_MODELS` (`v-flash` đứng đầu ở Vòng 2), không ghi ngoài `/tmp`/`self.logs_dir`, `setup()` cài 11 gói offline từ `/opt/vnpt_wheels/py312-linux.tar` (`VNPT_OFFLINE=1`).
