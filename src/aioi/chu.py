"""Bỏ dấu tiếng Việt — MỘT hàm cho cả lõi (audit Đợt 6, SRS-5.1zzzzzzz321). Trước đây 9 bản viết tay, chỗ giữ hoa thường chỗ không, chỗ quên "đ"."""
from __future__ import annotations

import re
import unicodedata


def doc_so(t: str) -> float | None:
    """Chữ số kiểu Việt → số: "1.200" / "1,200" = 1200 (dấu ngăn nghìn), "64,5" = 64.5 — một hàm cho prompt và cột DB (SRS-5.1zzzzzzz559)."""
    m = re.fullmatch(r"([1-9]\d{0,2}(?:[.,]\d{3})+)(?:[.,](\d{1,2}))?", t)
    try:
        return float(re.sub(r"[.,]", "", m[1]) + "." + (m[2] or "0")) if m else float(t.replace(",", "."))
    except ValueError:
        return None


def bo_dau(s: str | None) -> str:
    """Bỏ dấu, "đ"→"d", chữ thường: `bo_dau("Đồng Nai ĐƯỜNG") == "dong nai duong"`."""
    s = unicodedata.normalize("NFD", (s or "").replace("đ", "d").replace("Đ", "D"))
    return "".join(c for c in s if unicodedata.category(c) != "Mn").lower()
