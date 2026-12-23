"""Tool schemas and domain prompt for VNPT Track 2 harness v3."""
from __future__ import annotations

from .tools_v2 import SYSTEM_PROMPT as _SYSTEM_PROMPT_V2
from .tools_v2 import TOOL_SCHEMAS as _TOOL_SCHEMAS_V2

EDIT_FILE_TOOL: dict = {
    "type": "function",
    "function": {
        "name": "edit_file",
        "description": (
            "Sửa một đoạn ngắn trong tệp có sẵn bằng tìm-và-thay chính xác (khớp đúng 1 lần). "
            "Dùng công cụ này thay cho `write_file` khi chỉ cần chỉnh công thức, lọc dòng hoặc sửa lỗi trong script dài."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Đường dẫn tệp cần sửa trong container."},
                "target": {"type": "string", "description": "Đoạn văn bản gốc cần thay (khớp chính xác, xuất hiện đúng 1 lần)."},
                "replacement": {"type": "string", "description": "Đoạn văn bản mới thay thế."},
            },
            "required": ["path", "target", "replacement"],
        },
    },
}

TOOL_SCHEMAS_V3: list[dict] = list(_TOOL_SCHEMAS_V2) + [EDIT_FILE_TOOL]

_V3_ADDENDUM = """
11. **Dùng bảng chỉ mục trạng thái & sửa cục bộ (`v3`):**
    - Trước khi chạy lại `ls`, `curl`, hoặc đọc lại file cũ, hãy nhìn khối `[CHỈ MỤC HIỆN TẠI]` ở cuối để biết file nào đã tạo, khóa `pin_fact` nào đã ghim, thao tác ghi dữ liệu nào đã thực hiện thành công và các tọa độ click gần nhất.
    - Khi cần chỉnh một đoạn nhỏ trong script (`/tmp/solve.py`, v.v.), ưu tiên dùng `edit_file` thay vì ghi đè lại cả tệp bằng `write_file`."""

SYSTEM_PROMPT_V3: str = _SYSTEM_PROMPT_V2 + _V3_ADDENDUM
