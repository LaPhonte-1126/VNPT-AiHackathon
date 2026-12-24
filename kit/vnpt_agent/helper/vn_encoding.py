"""Pure-stdlib Vietnamese legacy encoding (TCVN3/ABC & VNI-Windows) decoder to UTF-8 NFC."""
from __future__ import annotations

import re
import unicodedata

# Standard TCVN3 (ABC 1-byte) -> Unicode mapping (ISO-8859-1 / cp1252 codepoints).
_TCVN3_MAP: dict[str, str] = {
    "\xa1": "\u0102",  # Ă
    "\xa2": "\u00c2",  # Â
    "\xa3": "\u00ca",  # Ê
    "\xa4": "\u00d4",  # Ô
    "\xa5": "\u01a0",  # Ơ
    "\xa6": "\u01af",  # Ư
    "\xa7": "\u0110",  # Đ
    "\xa8": "\u0103",  # ă
    "\xa9": "\u00e2",  # â
    "\xaa": "\u00ea",  # ê
    "\xab": "\u00f4",  # ô
    "\xac": "\u01a1",  # ơ
    "\xad": "\u01b0",  # ư
    "\xae": "\u0111",  # đ
    "\xb5": "\u00e0",  # à
    "\xb6": "\u1ea3",  # ả
    "\xb7": "\u00e3",  # ã
    "\xb8": "\u00e1",  # á
    "\xb9": "\u1ea1",  # ạ
    "\xbb": "\u1eb1",  # ằ
    "\xbc": "\u1eb3",  # ẳ
    "\xbd": "\u1eb5",  # ẵ
    "\xbe": "\u1eaf",  # ắ
    "\xc6": "\u1eb7",  # ặ
    "\xc7": "\u1ea7",  # ầ
    "\xc8": "\u1ea9",  # ẩ
    "\xc9": "\u1eab",  # ẫ
    "\xca": "\u1ea5",  # ấ
    "\xcb": "\u1ead",  # ậ
    "\xcc": "\u00e8",  # è
    "\xce": "\u1ebb",  # ẻ
    "\xcf": "\u1ebd",  # ẽ
    "\xd0": "\u00e9",  # é
    "\xd1": "\u1eb9",  # ẹ
    "\xd2": "\u1ec1",  # ề
    "\xd3": "\u1ec3",  # ể
    "\xd4": "\u1ec5",  # ễ
    "\xd5": "\u1ebf",  # ế
    "\xd6": "\u1ec7",  # ệ
    "\xd7": "\u00ec",  # ì
    "\xd8": "\u1ec9",  # ỉ
    "\xdc": "\u0129",  # ĩ
    "\xdd": "\u00ed",  # í
    "\xde": "\u1ecb",  # ị
    "\xdf": "\u00f2",  # ò
    "\xe1": "\u1ecf",  # ỏ
    "\xe2": "\u00f5",  # õ
    "\xe3": "\u00f3",  # ó
    "\xe4": "\u1ecd",  # ọ
    "\xe5": "\u1ed3",  # ồ
    "\xe6": "\u1ed5",  # ổ
    "\xe7": "\u1ed7",  # ỗ
    "\xe8": "\u1ed1",  # ố
    "\xe9": "\u1ed9",  # ộ
    "\xea": "\u1edd",  # ờ
    "\xeb": "\u1edf",  # ở
    "\xec": "\u1ee1",  # ỡ
    "\xed": "\u1edb",  # ớ
    "\xee": "\u1ee3",  # ợ
    "\xef": "\u00f9",  # ù
    "\xf1": "\u1ee7",  # ủ
    "\xf2": "\u0169",  # ũ
    "\xf3": "\u00fa",  # ú
    "\xf4": "\u1ee5",  # ụ
    "\xf5": "\u1eeb",  # ừ
    "\xf6": "\u1eed",  # ử
    "\xf7": "\u1eef",  # ữ
    "\xf8": "\u1ee9",  # ứ
    "\xf9": "\u1ef1",  # ự
    "\xfa": "\u1ef3",  # ỳ
    "\xfb": "\u1ef7",  # ỷ
    "\xfc": "\u1ef9",  # ỹ
    "\xfd": "\u00fd",  # ý
    "\xfe": "\u1ef5",  # ỵ
}
_TCVN3_TABLE = str.maketrans(_TCVN3_MAP)

# Canonical VNI-Windows (cp1252-decoded) 2-char sequences -> Unicode.
# Ref: VNI-Windows layout:
#   plain tones:    ø(à/è/ò/ù/ỳ)  ù(á/é/ó/ú/ý)  û(ả/ẻ/ỏ/ủ/ỷ)  õ(ã/ẽ/õ/ũ/ỹ)  ï(ạ/ẹ/ọ/ụ/ỵ)
#   circumflex:     â(â/ê/ô)      à(ầ/ề/ồ)      á(ấ/ế/ố)      å(ẩ/ể/ổ)      ã(ẫ/ễ/ỗ)      ä(ậ/ệ/ộ)
#   breve (a only): ê(ă)          è(ằ)          é(ắ)          ú(ẳ)          ü(ẵ)          ë(ặ)
#   horn (o/u):     ô(ơ)/ö(ư) followed by plain tone ø/ù/û/õ/ï
_VNI_MULTI: tuple[tuple[str, str], ...] = (
    # Lowercase a (circumflex / breve / plain tones)
    ("a\xe2", "\u00e2"), ("a\xe0", "\u1ea7"), ("a\xe1", "\u1ea5"), ("a\xe5", "\u1ea9"), ("a\xe3", "\u1eab"), ("a\xe4", "\u1ead"),
    ("a\xea", "\u0103"), ("a\xe8", "\u1eb1"), ("a\xe9", "\u1eaf"), ("a\xfa", "\u1eb3"), ("a\xfc", "\u1eb5"), ("a\xeb", "\u1eb7"),
    ("a\xf8", "\u00e0"), ("a\xf9", "\u00e1"), ("a\xfb", "\u1ea3"), ("a\xf5", "\u00e3"), ("a\xef", "\u1ea1"),
    # Lowercase e
    ("e\xe2", "\u00ea"), ("e\xe0", "\u1ec1"), ("e\xe1", "\u1ebf"), ("e\xe5", "\u1ec3"), ("e\xe3", "\u1ec5"), ("e\xe4", "\u1ec7"),
    ("e\xf8", "\u00e8"), ("e\xf9", "\u00e9"), ("e\xfb", "\u1ebb"), ("e\xf5", "\u1ebd"), ("e\xef", "\u1eb9"),
    # Lowercase o & ơ (\xf4)
    ("o\xe2", "\u00f4"), ("o\xe0", "\u1ed3"), ("o\xe1", "\u1ed1"), ("o\xe5", "\u1ed5"), ("o\xe3", "\u1ed7"), ("o\xe4", "\u1ed9"),
    ("o\xf8", "\u00f2"), ("o\xf9", "\u00f3"), ("o\xfb", "\u1ecf"), ("o\xf5", "\u00f5"), ("o\xef", "\u1ecd"),
    ("\xf4\xf8", "\u1edd"), ("\xf4\xf9", "\u1edb"), ("\xf4\xfb", "\u1edf"), ("\xf4\xf5", "\u1ee1"), ("\xf4\xef", "\u1ee3"),
    # Lowercase u & ư (\xf6)
    ("u\xf8", "\u00f9"), ("u\xf9", "\u00fa"), ("u\xfb", "\u1ee7"), ("u\xf5", "\u0169"), ("u\xef", "\u1ee5"),
    ("\xf6\xf8", "\u1eeb"), ("\xf6\xf9", "\u1ee9"), ("\xf6\xfb", "\u1eed"), ("\xf6\xf5", "\u1eef"), ("\xf6\xef", "\u1ef1"),
    # Lowercase y
    ("y\xf8", "\u1ef3"), ("y\xf9", "\u00fd"), ("y\xfb", "\u1ef7"), ("y\xf5", "\u1ef9"), ("y\xef", "\u1ef5"),
    # Uppercase A
    ("A\xc2", "\u00c2"), ("A\xc0", "\u1ea6"), ("A\xc1", "\u1ea4"), ("A\xc5", "\u1ea8"), ("A\xc3", "\u1eaa"), ("A\xc4", "\u1eac"),
    ("A\xca", "\u0102"), ("A\xc8", "\u1eb0"), ("A\xc9", "\u1eae"), ("A\xda", "\u1eb2"), ("A\xdc", "\u1eb4"), ("A\xcb", "\u1eb6"),
    ("A\xd8", "\u00c0"), ("A\xd9", "\u00c1"), ("A\xdb", "\u1ea2"), ("A\xd5", "\u00c3"), ("A\xcf", "\u1ea0"),
    # Uppercase E
    ("E\xc2", "\u00ca"), ("E\xc0", "\u1ec0"), ("E\xc1", "\u1ebe"), ("E\xc5", "\u1ec2"), ("E\xc3", "\u1ec4"), ("E\xc4", "\u1ec6"),
    ("E\xd8", "\u00c8"), ("E\xd9", "\u00c9"), ("E\xdb", "\u1eba"), ("E\xd5", "\u1ebc"), ("E\xcf", "\u1eb8"),
    # Uppercase O & Ơ (\xd4)
    ("O\xc2", "\u00d4"), ("O\xc0", "\u1ed2"), ("O\xc1", "\u1ed0"), ("O\xc5", "\u1ed4"), ("O\xc3", "\u1ed6"), ("O\xc4", "\u1ed8"),
    ("O\xd8", "\u00d2"), ("O\xd9", "\u00d3"), ("O\xdb", "\u1ece"), ("O\xd5", "\u00d5"), ("O\xcf", "\u1ecc"),
    ("\xd4\xd8", "\u1edc"), ("\xd4\xd9", "\u1eda"), ("\xd4\xdb", "\u1ede"), ("\xd4\xd5", "\u1ee0"), ("\xd4\xcf", "\u1ee2"),
    # Uppercase U & Ư (\xd6)
    ("U\xd8", "\u00d9"), ("U\xd9", "\u00da"), ("U\xdb", "\u1ee6"), ("U\xd5", "\u0168"), ("U\xcf", "\u1ee4"),
    ("\xd6\xd8", "\u1eea"), ("\xd6\xd9", "\u1ee8"), ("\xd6\xdb", "\u1eec"), ("\xd6\xd5", "\u1eee"), ("\xd6\xcf", "\u1ef0"),
    # Uppercase Y
    ("Y\xd8", "\u1ef2"), ("Y\xd9", "\u00dd"), ("Y\xdb", "\u1ef6"), ("Y\xd5", "\u1ef8"), ("Y\xcf", "\u1ef4"),
)

_VNI_SINGLE: dict[str, str] = {
    "\xf1": "\u0111",  # ñ -> đ
    "\xd1": "\u0110",  # Ñ -> Đ
    "\xf4": "\u01a1",  # ô -> ơ
    "\xd4": "\u01a0",  # Ô -> Ơ
    "\xf6": "\u01b0",  # ö -> ư
    "\xd6": "\u01af",  # Ö -> Ư
    "\xe6": "\u1ec9",  # æ -> ỉ
    "\xc6": "\u1ec8",  # Æ -> Ỉ
    "\xf3": "\u0129",  # ó -> ĩ
    "\xd3": "\u0128",  # Ó -> Ĩ
    "\xf2": "\u1ecb",  # ò -> ị
    "\xd2": "\u1eca",  # Ò -> Ị
}

_VN_UNICODE_RE = re.compile(r"[\u0102\u0103\u0110\u0111\u01a0\u01a1\u01af\u01b0\u1ea0-\u1ef9]")
_VNI_MARKER_RE = re.compile(
    r"(?:[aeouyAEOUY][\xe0-\xe5\xe8-\xeb\xef\xf5\xf8-\xfc\xc0-\xc5\xc8-\xcb\xcf\xd5\xd8-\xdc]"
    r"|[\xf1\xd1\xe6\xc6]|[\xf4\xd4\xf6\xd6][\xf8\xf9\xfb\xf5\xef\xd8\xd9\xdb\xd5\xcf]?)"
)
_TCVN3_STRONG_RE = re.compile(r"[\xa7-\xae\xb5-\xb9\xbb-\xbe\xc6-\xc9\xcb\xd1-\xd8\xdc\xde\xdf\xe4-\xee\xf1\xf5-\xf9\xfb\xfe]")


def tcvn3_to_unicode(text: str) -> str:
    """Convert TCVN3 (ABC 1-byte) encoded string to UTF-8 NFC."""
    if not text:
        return ""
    return unicodedata.normalize("NFC", text.translate(_TCVN3_TABLE))


_VNI_LOOKUP: dict[str, str] = {**dict(_VNI_MULTI), **_VNI_SINGLE}
_VNI_TOKEN_RE = re.compile(
    "|".join(re.escape(k) for k in sorted(_VNI_LOOKUP, key=len, reverse=True))
)


def vni_to_unicode(text: str) -> str:
    """Convert VNI-Windows encoded string to UTF-8 NFC (single-pass; never re-translates output)."""
    if not text:
        return ""
    return unicodedata.normalize("NFC", _VNI_TOKEN_RE.sub(lambda m: _VNI_LOOKUP[m.group(0)], text))


def detect_vn_encoding(text: str) -> str:
    """Heuristically classify text as 'unicode', 'tcvn3', 'vni', or 'unknown'."""
    if not text:
        return "unknown"
    n_unicode = len(_VN_UNICODE_RE.findall(text))
    n_tcvn_strong = len(_TCVN3_STRONG_RE.findall(text))
    n_vni = len(_VNI_MARKER_RE.findall(text))
    if n_unicode >= 2 and n_unicode >= n_tcvn_strong and n_unicode >= n_vni:
        return "unicode"
    if n_vni >= 2 and n_vni >= n_tcvn_strong and n_unicode == 0:
        return "vni"
    if n_tcvn_strong >= 2 and n_unicode == 0:
        return "tcvn3"
    if n_unicode >= 1:
        return "unicode"
    if n_vni >= 1 and n_vni > n_tcvn_strong:
        return "vni"
    if n_tcvn_strong >= 1:
        return "tcvn3"
    return "unknown"


def auto_decode_vn(text: str) -> tuple[str, str]:
    """Auto-detect and normalize Vietnamese legacy encodings to UTF-8 NFC."""
    enc = detect_vn_encoding(text)
    if enc == "tcvn3":
        return tcvn3_to_unicode(text), "tcvn3"
    if enc == "vni":
        return vni_to_unicode(text), "vni"
    if enc == "unicode":
        return unicodedata.normalize("NFC", text), "unicode"
    return text, "unknown"
