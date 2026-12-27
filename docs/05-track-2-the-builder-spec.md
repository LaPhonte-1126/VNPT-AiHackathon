# Track 2 – The Builder: Tài liệu cổng thi & đặc tả API (v1.0)

> **Nguồn:** Thu thập trực tiếp từ `https://hackathon.vnptai.io/track-2` và tài liệu `VNPT-AI-Hackathon-2026_LLM-API-Integration_v1.0.pdf` (phiên bản 1.0, ngày 21/12/2026) tối **22/12/2026**.

## 1. Trạng thái tài khoản & nộp bài trong cổng

- **Track đăng ký:** Track 2 – The Builder (`https://hackathon.vnptai.io/track-2`; `/track-1` trả về 404).
- **Vòng hiện tại:** `Track 2 · Vòng 1: Test the limit`.
- **Hạn nộp:** `30/12/2026`.
- **Lượt nộp trong ngày:** `5 / 5` lượt (mở lại lúc `00:00`).
- **Tình trạng bài nộp:** Chưa có bài nộp nào.
- **Tệp đã tải về workspace:**
  - `vnptai-track2-kit-public-100.zip` (~36,9 MiB) — starter kit + 100 nhiệm vụ công khai.
  - `docs/VNPT-AI-Hackathon-2026_LLM-API-Integration_v1.0.pdf` (12 trang) — tài liệu tích hợp LLM API.
- **Chưa kích hoạt / cần tự tải:**
  - **API Key** (`Download API Keys` trên tab `Hướng dẫn`): bạn tự tải và dán vào `.env.team` (không lưu vào git/code/log/Docker image).
  - **Dockerfile Instructions**: nút trên tab `Hướng dẫn` hiện chưa phản hồi (Vòng 2 nhận Docker từ `31/12/2026`).

## 2. Quy trình chạy & nộp bài Vòng 1 (CLI `track2`)

```bash
# 1. Chạy toàn bộ nhiệm vụ bằng harness của đội
track2 batch run --batch-id b0005 --agent-import-path goi_cua_doi.agent:LopAgent

# 2. Đóng gói kết quả thành tệp ZIP (xuất ra batch_b0005.zip ở thư mục gốc của kit)
track2 submit pack b0005
```

- Mỗi lần nộp dùng một `batch-id` mới.
- Chỉ nhận 1 tệp `.zip`, dung lượng tối đa **200 MB**.
- **Không chỉnh sửa tệp ZIP sau khi đóng gói** — bài bị chỉnh sửa là không hợp lệ và nhận **0 điểm**.
- `track2 submit pack` **tự từ chối đóng gói nếu phát hiện API key trong tệp kết quả**.
- Điểm cập nhật tự động (thường trong ~1 phút).

## 3. Ảnh chụp bảng xếp hạng Vòng 1 (`23:02`, `22/12/2026`)

- Tổng cộng **39 đội thi** trên bảng xếp hạng (chỉ mang tính tham khảo, lấy bài điểm cao nhất mỗi đội).
- **Top 10 tham chiếu:** `1. AI Chicken (96,1)` · `2. bo4sieudang (96,1)` · `3. C1601 (95,2)` · `4. Beelliards (95,0)` · `5. deja vu (95,0)` · `6. BK3T (94,8)` · `7. hoangf (94,2)` · `8. Hieu Techies (94,1)` · `9. lncg (93,9)` · `10. Original (93,9)`.

## 4. Đặc tả tích hợp LLM API (`VNPT-AI-Hackathon-2026_LLM-API-Integration_v1.0.pdf`)

### 4.1 Cấu hình `.env.team` & kiểm tra

```env
VNPTAI_API_KEY=<API key của đội>
VNPTAI_BASE_URL=https://api.genai.vnpt.vn/llm/v1
VNPTAI_MODELS=vnptai-hackathon-2026/v-swift,vnptai-hackathon-2026/v-flash,vnptai-hackathon-2026/v-pro
```

Kiểm tra kết nối bằng: `track2 doctor`.

**Quy định bắt buộc:** Mọi lệnh gọi mô hình phải đi qua gateway của BTC bằng API key của đội. **Sử dụng mô hình ngoài 3 mô hình bên dưới sẽ bị loại.**

### 4.2 3 mô hình được cấp

| Mô hình | `model` ID | Phù hợp với | Ngữ cảnh | Suy luận (`thinking`) |
| :--- | :--- | :--- | :---: | :--- |
| **V Flash** | `vnptai-hackathon-2026/v-flash` | Lập trình, tác vụ đơn giản | **128K token** | Bật hoặc tắt (`enable_thinking`) |
| **V Swift** | `vnptai-hackathon-2026/v-swift` | Phần lớn tác vụ | **64K token** | Bật hoặc tắt (`enable_thinking`) |
| **V Pro** | `vnptai-hackathon-2026/v-pro` | Tác vụ phức tạp, chuỗi thao tác dài | **64K token** | 3 mức (`low` / `medium` / `xhigh`) |

- Cả 3 đều nhận **văn bản + ảnh** và đều hỗ trợ **tool calling**. Suy luận mặc định **tắt**.
- Giới hạn ngữ cảnh tính gộp: tin nhắn + ảnh + khai báo tool + `reasoning_content` + câu trả lời.

### 4.3 Tham số API quan trọng (`POST /chat/completions`)

- **Endpoint:** `POST https://api.genai.vnpt.vn/llm/v1/chat/completions` (`Authorization: Bearer ${VNPTAI_API_KEY}`).
- **System prompt:** chỉ dùng **một** tin nhắn `system` đặt ở đầu (thiếu `system` mô hình thường mở đầu bằng lời chào/tự giới thiệu).
- **Tham số lấy mẫu tham khảo:** `temperature = 1.0`, `top_p = 0.95` (khi bật suy luận); `temperature = 0.7`, `top_p = 0.8` (khi tắt). *(Với bài chấm độ ổn định 3 lượt chạy ở Vòng 2, cần tự benchmark `temperature` thấp vs mặc định.)*
- **Bật suy luận:**
  - `V Flash` / `V Swift`: `extra_body={"chat_template_kwargs": {"enable_thinking": True}}`.
  - `V Pro`: `reasoning_effort` = `"low"` | `"medium"` | `"xhigh"` | bỏ trống (tắt). **Không hỗ trợ** `minimal`, `high`, `max`.
  - Khi bật suy luận nên đặt `max_tokens >= 8192` (vì phần suy luận tính vào `max_tokens`; nếu `content` rỗng và `finish_reason == "length"` là suy luận đã cạn `max_tokens`).
- **Ảnh (Vision):** base64 `image_url` trong tin nhắn `user` hoặc `tool` (**không đặt trong `system`**). Chi phí ~`1 token / 1.024 điểm ảnh` (ảnh `1920×1080` ~2.000 token) → nên resize/crop trước khi gửi.
- **Tool Calling:**
  - Ở chế độ `auto`, mô hình (nhất là **V Flash**) có thể trả lệnh dạng văn bản thay vì `tool_calls` → đặt `tool_choice="required"` khi bước đó bắt buộc gọi công cụ.
  - `arguments` là chuỗi JSON có thể sai format/tên tham số → validate trước khi thực thi.
  - Giữ nguyên message `assistant` có `tool_calls` và trả đúng 1 message `tool` cho mỗi `tool_call_id`.
- **Ghi log:** Response trả về `id` — harness cần ghi `id` này vào `trajectory.json` cùng nội dung mô hình trả lời.
- **Tham số phụ đặc thù SDK `openai`:** `top_k`, `repetition_penalty`, `chat_template_kwargs` đặt trong `extra_body`.
- **Structured output:** hỗ trợ `response_format` (`json_object` hoặc `json_schema`).
- **Song song / giới hạn tool:** `parallel_tool_calls` (mặc định `true`; đặt `false` = tối đa 1 tool/lượt).

### 4.4 Mã lỗi cần xử lý trong harness

- `400` (`policy_service_error`): thiếu API key.
- `400` (`IDG-00000418`): sai/thu hồi key hoặc sai tên model.
- `400` (`bad_request`): vượt giới hạn ngữ cảnh → rút gọn lịch sử hoặc giảm kích thước ảnh.
- `400` (`invalid_request`): thiếu trường bắt buộc.
- `403` (`IDG-00000403`): key không có quyền dùng model đó.
- `404`: sai đường dẫn (hoặc sai key khi chạy `track2 doctor`).
- `429`: vượt hạn mức / gửi quá nhanh → chờ và retry, giảm đồng thời.
- `500` / `503`: lỗi tham số/dịch vụ tạm thời → đọc `error.message` trước khi retry.

### 4.5 Ràng buộc runtime & bảo mật của harness

- **Bắt buộc dùng `AsyncOpenAI`** (nhiều nhiệm vụ chạy song song trong cùng một tiến trình; lời gọi đồng bộ sẽ block).
- Khi chạy bằng `track2`, harness lấy URL và API key từ `self.model_connection` (`resolved_base_url`, `api_key`) và danh sách model từ `os.environ["VNPTAI_MODELS"]`.
- **Hạn mức API v1.2 (24/12/2026, mục 3.8):** `200.000` token/phút và **`20` yêu cầu/phút** tính chung; phân bổ `6:5:4` (`V Flash`: `80.000`/phút · `60M`/ngày, `V Swift`: `66.700`/phút · `50M`/ngày, `V Pro`: `53.300`/phút · `40M`/ngày). Khi gặp `429`, bắt `openai.RateLimitError` và chờ sang phút kế tiếp.
- **Mặc định an toàn:** `timeout=120, max_retries=2` (một lời gọi có thể kéo dài tới 6 phút).
- **Bắt lỗi trong harness:** `try/except openai.APIError` để tự retry, rút gọn ngữ cảnh hoặc fallback model — **nhiệm vụ bị crash harness nhận 0 điểm**.
- **Hỗ trợ kỹ thuật BTC:** `vnptai@vnpt.vn` hoặc `088 956 1166` (gửi kèm thời điểm, tên model, mã HTTP, nội dung `error`, `id` phản hồi — tuyệt đối không gửi API key).

## 5. Đặc tả Vòng 2 (Private Test — Docker, v1.0 12/2026)

Nguồn: [Tài_liệu_mô_tả_phương_thức_nộp_bài_Track_2_The_Builder_Vòng_2.pdf](Tài_liệu_mô_tả_phương_thức_nộp_bài_Track_2_The_Builder_Vòng_2.pdf).

- **Thời gian & giới hạn nộp:** chỉ nhận trong **`31/12/2026` (`00:00–23:59`)**, tối đa **`3` lần**, tính lần cuối.
- **2 tệp nộp trên Google Drive (chia sẻ *"Bất kỳ ai có đường liên kết"*, kèm `sha256` trên portal):**
  - `code.zip` (`<= 1 GB`): gốc gồm `submission.json` (`{"agent_import_path": "vnpt_agent.agent:VNPTBuilderAgent"}`), `vnpt_agent/` (khớp từng file với `/harness/vnpt_agent/` trong image), `Dockerfile`, `requirements.txt` (có `harbor==0.27.0`), `README.md`, `bao_cao_ky_thuat.pdf` (`<= 5` trang). **Không chứa `.env*` hay API key.**
  - `image.tar.gz` (`<= 2 GB`): đúng `1` image `linux/amd64`, Python `3.12`, `harbor==0.27.0`, `WORKDIR /harness`, đọc được bởi `uid 65534`, không dùng `VOLUME`, tên không bắt đầu bằng `btc-`/`doi/` hay trùng tên có sẵn.
- **Môi trường chạy harness:** không mạng ngoài, `--read-only`, `--user 65534:65534`, ghi được `/tmp` (`1 GB`), `/work` (`1 GB`, `HOME`), `self.logs_dir`; `2 vCPU`, `4 GB RAM`. Vẫn bắt buộc ghi `trajectory.json` vào `self.logs_dir`.
- **Thứ tự `VNPTAI_MODELS` Vòng 2 (KHÁC Vòng 1):** `v-flash`, `v-swift`, `v-pro` → `model_connection.model_id` là **`vnptai-hackathon-2026/v-flash`**. Harness bắt buộc tìm theo tên thay vì dùng `model_id` trực tiếp.
- **Môi trường task:** không mạng ngoài (kể cả PyPI/Debian); gói bổ sung đóng sẵn trong image harness (`wheels/py312-linux.tar`) rồi upload qua `upload_file`. **Task GUI chỉ được làm qua màn hình (ảnh chụp + chuột/bàn phím).**
- **Hạn mức Vòng 2 (riêng TỪNG task, chung 3 model):** `30` req/phút, `300.000` token/phút, `5` req đồng thời; BTC không chạy lại nếu `429`/`5xx`/hết giờ. Điểm hiệu quả token chỉ tính từ phản hồi thành công.
- **Lệnh đóng gói & tự kiểm (trong WSL Ubuntu):** `bash src/pack_round2.sh`.
