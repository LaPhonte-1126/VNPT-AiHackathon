# Tiến hóa harness so với baseline (`main` `a42bfbb`)

Tóm tắt ngắn gọn các mốc chính và bằng chứng đo — chỉ giữ kết luận còn hiệu lực. Vận hành chi tiết xem [NOTES.md](file:///C:/prc/VNPT/NOTES.md).

## 1. Bảng so sánh (`100/100` task public vs `REF_CODEX`)

| Mốc | Kiến trúc / Model chính | Portal | `exact_both` | `exact_out` | `exact_db` | Ghi chú |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| Baseline `terminus-2` | 1 tool bash, `v-swift`, không nén | — | — | — | — | dự phóng `~61.9M`, `d3` `776K` |
| `b0002` | Harness đời đầu, `98.7% v-pro` | `47.3` | `36/100` | `42/100` | `60/100` | `35.87M`, `MOD_NOT_FOUND=50` |
| `b0011` | `balanced` (`64.3% v-swift` cũ) | `29.5` | `20/100` | `26/100` | `56/100` | `19.82M`, `exc=5` |
| `ref_pro_100` | Wave 8, `100% v-pro` (`87.3% low`) | chưa nộp | **`44/100`** | `48/100` | `68/100` | `29.77M`, `exc=0` |
| `b0014` (`14` bài `d1`) | Wave 9–11, `100% v-pro` | dừng | **`7/14` `d1`** | **`10/14` `d1`** | **`8/14` `d1`** | vs Wave 8 `d1`: `4/14`, `5/14`, `5/14` |
| `b0016` (`8` bài `d1`) | Wave 14 `balanced` (`v-flash 42.5%`) | dừng | `2/8` `d1` | `4/8` `d1` | `2/8` `d1` | `607.4K` (`+21.6%` vs `b0014`) |
| `main` `a42bfbb` (`b0017`) | Wave 15–16, `mode=pro` (`xhigh/med/low`) | đang chạy | — | — | — | `ALL_OFFLINE_CHECKS_PASS` (`22.7ms`) |

## 2. Kết luận còn hiệu lực sau thực nghiệm

- **Đã loại bỏ:** (1) thả `v-swift` tắt thinking không kế hoạch (`b0011`: `47.3→29.5`); (2) bật `enable_thinking=True` cho `v-flash` ở vòng tool-calling (`b0015`: `32` lượt lặp `8K` token và đè `policy`); (3) giao `exec_python` lõi cho `v-flash` tắt thinking (`b0016`: `both 2/8 vs 5/8`, `+21.6%` token so với `b0014` `100% v-pro`).
- **Đang áp dụng trên `b0017` (`main` `a42bfbb`):**
  - `mode=pro`: `v-pro xhigh` lập kế hoạch bước `1`/`2` + `policy` (`cap=2`), `medium` bước khó/sửa lỗi/GUI chuyển màn/chốt đầu (`cap=8`), `low` thực thi thường & GUI ảnh thường (`"high"` trả HTTP 500).
  - Hạ tầng & phòng lỗi gốc (Wave 8–16): `vnpt_kit.py` offline + giải mã TCVN3/VNI + `ocr/index.json` + `merged_cells`/`row/@r` XLSX + `IDEMPOTENT_SKIP` (`POST`/`PUT`/`PATCH` đã `2xx`) + `post_many` fail-fast `405/415/501` + bỏ chặn mềm giả khi `POST`+`GET` chung bước + cảnh báo `"null"`/`"unknown"` cả không OCR + chặn `answer.json` rỗng sau khi ghi DB + vá `WinError 206`/`APITimeoutError`/`429` theo `v1.2`/marker nén code `\n# [rút gọn ...]`.
  - Riêng `balanced` đã thu hẹp `v-flash` chỉ cho lượt đọc/quét/OCR thuần (không giao `exec_python`).
