"""Công cụ phía Bán / Ký gửi: định giá tham khảo, tra pháp lý sổ, tính phí môi giới (SRS-5.1zzzzzzz390, 06/11/2026; sửa 08/11/2026).

- dinh_gia_tham_khao: dải đơn giá tham khảo theo VÙNG (quận/huyện/tỉnh) × loại hình, nhân diện tích. Bảng `_BANG_GIA_BENCHMARK` là số
  cứng ước lượng, chưa phải dữ liệu giao dịch — bot luôn nói "tham khảo". Không nhận ra vùng / loại hình không có trong bảng → trả
  "không có số", KHÔNG mặc định nội thành (bản 06/11 đoán nội thành cho mọi nơi lạ và coi "Quận 1" khớp trong "Quận 12").
- kiem_tra_phap_ly_so: tra `phap_ly.tra_loi` (bản đã sửa trên DB đè bản trong code).
- tinh_phi_moi_gioi: mức phí một nguồn `prompts.muc_phi` theo `Conversation.vai_phi`, tiền tính từ `revenue`. Chỉ nêu hai cam kết đã có
  trong hệ thống: 0 đồng trước (chỉ thu khi giao dịch thành công) và ẩn số nhà trên web (FR-104). Bản 06/11 hứa thêm "3 Thật", "lên Top",
  "soạn tin AI 30 giây", "hỗ trợ công chứng trọn gói", "che SĐT" — hệ thống không có cam kết đó.
"""
from __future__ import annotations

import re
from typing import Any

from . import phap_ly
from .chu import doc_so
from .phap_ly import tien
from .revenue import RENTAL_FEE_MONTHS, SALE_FEE_RATE, SellerRole


# Bảng đơn giá đất / căn hộ tham khảo trung bình thị trường (triệu đồng / m² đất với nhà/đất, hoặc m² sàn với chung cư)
# Các quận trung tâm, nội thành, ngoại thành và vùng ven TP.HCM & lân cận
_BANG_GIA_BENCHMARK: dict[str, dict[str, tuple[int, int]]] = {
    # Khu vực Trung tâm (Q.1, Q.3, Q.10, Phú Nhuận)
    "trung_tam": {
        "nha_pho": (180, 320),
        "mat_bang": (220, 400),
        "can_ho": (75, 150),
        "dat_nen": (150, 280),
        "biet_thu": (220, 380),
    },
    # Nội thành phát triển (Q.7, Bình Thạnh, Gò Vấp, Tân Bình, Tân Phú, TP. Thủ Đức / Q.2, Q.9)
    "noi_thanh": {
        "nha_pho": (90, 160),
        "mat_bang": (110, 200),
        "can_ho": (45, 80),
        "dat_nen": (55, 100),
        "biet_thu": (120, 220),
        "kho_xuong": (25, 45),
    },
    # Ngoại thành (Q.8, Q.12, Bình Tân, Nhà Bè, Hóc Môn, Bình Chánh)
    "ngoai_thanh": {
        "nha_pho": (50, 95),
        "mat_bang": (60, 110),
        "can_ho": (30, 48),
        "dat_nen": (30, 55),
        "biet_thu": (65, 120),
        "kho_xuong": (15, 30),
    },
    # Vùng ven (Long An, Bình Dương, Đồng Nai, Bà Rịa - Vũng Tàu, Tây Ninh)
    "vung_ven": {
        "nha_pho": (25, 50),
        "mat_bang": (30, 60),
        "can_ho": (22, 38),
        "dat_nen": (12, 30),
        "biet_thu": (35, 70),
        "kho_xuong": (8, 20),
    },
}

# Tên vùng đã bỏ dấu, viết thường, tách bằng dấu cách. Khớp theo NGUYÊN TỪ ("quan 1" không khớp trong "quan 12"), tên dài thử trước.
_KHU_VUC_PHAN_VUNG: dict[str, str] = {
    "quan 1": "trung_tam", "quan 3": "trung_tam", "quan 4": "trung_tam", "quan 5": "trung_tam", "quan 10": "trung_tam",
    "phu nhuan": "trung_tam",
    "quan 6": "noi_thanh", "quan 11": "noi_thanh", "quan 7": "noi_thanh", "binh thanh": "noi_thanh", "go vap": "noi_thanh",
    "tan binh": "noi_thanh", "tan phu": "noi_thanh", "thu duc": "noi_thanh", "quan 2": "noi_thanh", "quan 9": "noi_thanh",
    "quan 8": "ngoai_thanh", "quan 12": "ngoai_thanh", "binh tan": "ngoai_thanh", "nha be": "ngoai_thanh", "hoc mon": "ngoai_thanh",
    "binh chanh": "ngoai_thanh", "can gio": "ngoai_thanh", "cu chi": "ngoai_thanh",
    "long an": "vung_ven", "binh duong": "vung_ven", "dong nai": "vung_ven", "ba ria": "vung_ven", "vung tau": "vung_ven",
    "tay ninh": "vung_ven",
}

# Loại hình (slug `TYPE_TO_GROUP`) → hàng trong bảng giá. Loại không có ở đây (đất nông nghiệp, SKC, toà nhà, phòng trọ…) → không có số.
_LOAI_BANG: dict[str, str] = {
    "nha_pho": "nha_pho", "nha_cap_4": "nha_pho",
    "biet_thu": "biet_thu",
    "chung_cu": "can_ho", "can_ho": "can_ho", "officetel": "can_ho", "penthouse": "can_ho",
    "dat": "dat_nen", "dat_tho_cu": "dat_nen", "dat_nen": "dat_nen",
    "mat_bang": "mat_bang", "shophouse_du_an": "mat_bang",
    "kho_xuong": "kho_xuong", "kho_bai": "kho_xuong", "nha_xuong": "kho_xuong",
}


def _chuan_ten(chu: str) -> str:
    """Bỏ dấu, viết thường, ký tự không phải chữ/số thành dấu cách; "q1" / "q.1" / "quận 1" → "quan 1"."""
    from .chu import bo_dau
    tu = "".join(c if c.isalnum() else " " for c in bo_dau(chu.lower())).split()
    ra: list[str] = []
    for i, t in enumerate(tu):
        if t == "q" and i + 1 < len(tu) and tu[i + 1].isdigit():
            ra.append("quan")
        elif t[:1] == "q" and t[1:].isdigit():
            ra += ["quan", t[1:]]
        else:
            ra.append(t)
    return " ".join(ra)


def _phan_vung(khu_vuc: str, phuong: str = "") -> str | None:
    """Vùng giá của quận/huyện/tỉnh; không nhận ra → None (không đoán). Địa chỉ viết từ nhỏ tới lớn nên lấy tên đứng SAU cùng ("Tân Bình, Long An"
    → Long An); tên phường chỉ xét khi chưa rõ quận / tỉnh, tên đường không xét (SRS-5.1zzzzzzz559)."""
    kv = f" {_chuan_ten(khu_vuc)} "
    co = [(kv.rfind(f" {t} "), len(t), t) for t in _KHU_VUC_PHAN_VUNG if f" {t} " in kv]
    if co:
        return _KHU_VUC_PHAN_VUNG[max(co)[2]]
    return _phan_vung(phuong) if phuong and re.sub(r"\b(?:thanh pho|tp|ho chi minh|hcm|tphcm|sai gon)\b", "", kv).strip() == "" else None


def tinh_dinh_gia_tham_khao(
    khu_vuc: str = "",
    phuong: str = "",
    duong: str = "",
    du_an: str = "",
    loai_hinh: str = "nha_pho",
    dien_tich: float = 0.0,
    gia_chu_dinh_ban: int = 0,
    deal: str = "ban",
    project: Any = None,
) -> dict[str, Any]:
    """Tính toán dải đơn giá và tổng giá tham khảo (AVM)."""
    if deal == "thue":   # SRS-5.1zzzzzzz559: dự án và bảng vùng đều là giá BÁN
        return {"nguon": "khong_co", "khu_vuc": khu_vuc, "loai_hinh": loai_hinh, "ly_do": "bảng tham khảo là giá bán, chưa có giá thuê"}
    # 1. Dự án có sẵn thông tin giá
    if project is not None and getattr(project, "goc", None):
        gia_rao_da = project.goc.get("giá rao bán thị trường")
        if gia_rao_da:
            return {
                "nguon": "du_an",
                "du_an": project.name or du_an,
                "mo_ta_gia": str(gia_rao_da).strip(),
                "gia_chu_dinh_ban": gia_chu_dinh_ban,
            }

    # 2. Tính theo vùng × loại hình — thiếu một trong hai thì không có số
    vung = _phan_vung(khu_vuc, phuong)
    lh_chuan = _LOAI_BANG.get((loai_hinh or "").strip().lower())
    don = _BANG_GIA_BENCHMARK.get(vung or "", {}).get(lh_chuan or "")
    if not don:
        return {"nguon": "khong_co", "khu_vuc": khu_vuc, "loai_hinh": loai_hinh,
                "ly_do": "chưa nhận ra quận/huyện/tỉnh" if not vung else "bảng tham khảo chưa có loại hình này ở vùng đó"}
    don_gia_min, don_gia_max = don

    gia_min = 0
    gia_max = 0
    if dien_tich > 0:
        gia_min = int(don_gia_min * 1_000_000 * dien_tich)
        gia_max = int(don_gia_max * 1_000_000 * dien_tich)

    return {
        "nguon": "thi_truong",
        "khu_vuc": khu_vuc,
        "vung": vung,
        "phuong": phuong,
        "duong": duong,
        "loai_hinh": lh_chuan,
        "don_gia_min": don_gia_min,
        "don_gia_max": don_gia_max,
        "dien_tich": dien_tich,
        "gia_min": gia_min,
        "gia_max": gia_max,
        "gia_chu_dinh_ban": gia_chu_dinh_ban,
        "deal": deal,
    }


_GIA_M2_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*[-–]\s*(\d+(?:[.,]\d+)?)\s*triệu\s*/\s*m|(\d+(?:[.,]\d+)?)\s*triệu\s*/\s*m", re.I)


def don_gia_du_an(p: dict[str, Any]) -> tuple[float, float] | None:
    """Đơn giá niêm yết (triệu/m²) của một dự án trong kho `projects` (SRS-5.1zzzzzzz502). Ô `price_min` / `price_max` LẪN đơn vị — khi là giá cả
    căn ("2,5 tỷ"), khi là giá mỗi m² ("33,93 triệu") — nên không dùng; chỉ lấy ô giá mỗi m² có cấu trúc (`specs.gia_m2_min/max`) hoặc cụm
    "(32 - 42 triệu/m2)" trong `specs.gia_dong`. Ngoài 5–1.000 triệu/m² → bỏ (dữ liệu hỏng). Không có → None, không đoán."""
    sp = p.get("specs") if isinstance(p.get("specs"), dict) else {}
    thap, cao = sp.get("gia_m2_min"), sp.get("gia_m2_max")
    if isinstance(thap, (int, float)) and isinstance(cao, (int, float)) and thap and cao:
        lo, hi = thap / 1e6, cao / 1e6
    else:
        m = _GIA_M2_RE.search(str(sp.get("gia_dong") or ""))
        if not m:
            return None
        if m.group(1):
            lo, hi = float(m.group(1).replace(",", ".")), float(m.group(2).replace(",", "."))
        else:
            lo = hi = float(m.group(3).replace(",", "."))
    lo, hi = min(lo, hi), max(lo, hi)
    return (lo, hi) if 5 <= lo and hi <= 1000 else None


def dong_don_gia_du_an(kho: Any, du_an: str, gia_chu: int = 0, dien_tich: float = 0.0) -> str:
    """Dòng dữ kiện cho công cụ định giá: đơn giá niêm yết của dự án chủ nhắc, lấy từ kho dự án chung (2.819 dự án), kèm đối chiếu với đơn
    giá của chủ khi biết giá và diện tích. Kho hụt / không khớp dự án / dự án không có đơn giá → "" (không dòng nào)."""
    ten = (du_an or "").strip()
    if len(ten) < 3 or getattr(kho, "tra_du_an", None) is None:
        return ""
    try:
        kq = kho.tra_du_an(ten)
    except Exception:  # noqa: BLE001 — định giá vẫn chạy, chỉ thiếu dòng dự án
        return ""
    p = kq.get("du_an") if isinstance(kq, dict) else None
    if not isinstance(p, dict) or kq.get("khop") not in ("ro", "gan"):
        return ""
    dg = don_gia_du_an(p)
    if not dg:
        return ""
    lo, hi = dg
    khoang = f"{lo:g}–{hi:g}" if lo != hi else f"{lo:g}"
    d = (f"- ĐƠN GIÁ NIÊM YẾT DỰ ÁN \"{p.get('name')}\" (kho dự án; giá niêm yết tham khảo, chưa phải giá giao dịch): {khoang} triệu/m².\n")
    if kq.get("khop") == "gan":
        d += "  (tên dự án khớp gần đúng — nhắc TÊN ĐẦY ĐỦ để chủ xác nhận đúng dự án; không phải dự án của chủ thì bỏ qua dòng này)\n"
    if gia_chu > 0 and dien_tich > 0:
        chu = gia_chu / dien_tich / 1e6
        muc = "thấp hơn" if chu < lo * 0.9 else "cao hơn" if chu > hi * 1.1 else "nằm trong / sát"
        d += (f"  Đối chiếu: đơn giá chủ khoảng {chu:.0f} triệu/m² — {muc} khoảng niêm yết của dự án. Nói NHẸ đúng một câu, không đưa con số giá "
              "mới, không khuyên tăng / giảm.\n")
    return d


def _mot_so(v: Any) -> float:
    """Ô diện tích là MỘT con số ("60", "60m2", "1.200 m²") → số; khác khuôn ("4x15") → 0 để model tự đọc rồi truyền."""
    m = re.fullmatch(r"\s*(?:khoảng\s+)?(\d+(?:[.,]\d+)*)\s*(?:m2|m²|m\s*vuông)?\s*", str(v or ""), re.I)
    return (doc_so(m[1]) or 0.0) if m else 0.0


def dinh_gia_tham_khao_tool(engine: Any, conv: Any, project: Any, vao: dict[str, Any]) -> str:
    """Xử lý lệnh gọi công cụ dinh_gia_tham_khao."""
    khu_vuc = str(vao.get("khu_vuc") or "")
    phuong = str(vao.get("phuong") or "")
    duong = str(vao.get("duong") or "")
    du_an = str(vao.get("du_an") or "")
    loai_hinh = str(vao.get("loai_hinh") or "")
    dien_tich = _mot_so(vao.get("dien_tich"))
    gia_chu = int(vao.get("gia_chu_dinh_ban") or 0)
    deal = str(vao.get("deal") or ("thue" if getattr(getattr(conv, "prop", None), "is_rental", False) else "ban"))

    # Thiếu thì lấy từ căn đang nói. Loại hình là THUỘC TÍNH `prop.loai_hinh` (không nằm trong `fields` — bản 06/11 đọc nhầm chỗ, luôn ra
    # nhà phố). Diện tích chỉ lấy khi ô là một con số trơn; "4x15", "50m2 đất 40m2 sàn" để model tự đọc rồi truyền `dien_tich`.
    prop = getattr(conv, "prop", None) if conv else None
    if prop is not None:
        f = getattr(prop, "fields", {}) or {}
        khu_vuc = khu_vuc or ", ".join(str(f[k]) for k in ("quan", "tinh") if f.get(k)) or str(f.get("dia_chi") or "")
        phuong = phuong or str(f.get("phuong") or "")
        duong = duong or str(f.get("duong") or "")
        du_an = du_an or str(f.get("du_an") or "")
        loai_hinh = loai_hinh or str(getattr(prop, "loai_hinh", "") or "")
        if dien_tich <= 0:
            dien_tich = next((v for k in ("dien_tich_dat", "dien_tich", "dien_tich_nha") if (v := _mot_so(f.get(k)))), 0.0)
            if dien_tich <= 0:   # SRS-5.1zzzzzzz564: chủ chỉ cho "4x16"
                from .schema import dien_tich_tu_kich_thuoc
                dien_tich = _mot_so(dien_tich_tu_kich_thuoc(f))

    kq = tinh_dinh_gia_tham_khao(
        khu_vuc=khu_vuc,
        phuong=phuong,
        duong=duong,
        du_an=du_an,
        loai_hinh=loai_hinh,
        dien_tich=dien_tich,
        gia_chu_dinh_ban=gia_chu,
        deal=deal,
        project=project,
    )

    dong_da = "" if deal == "thue" else dong_don_gia_du_an(getattr(engine, "_convstore", None), du_an, gia_chu, dien_tich)   # SRS-5.1zzzzzzz502: dữ liệu dự án trong kho

    if kq.get("nguon") == "khong_co":
        if deal == "thue":   # căn đang rao gần được so cùng loại giao dịch (RPC lọc `deal`) — nguồn số duy nhất cho giá thuê
            from . import so_sanh
            kq_gan = so_sanh.can_gan(getattr(engine, "_convstore", None), getattr(getattr(conv, "active", None), "listing_id", None))
            dong_da = so_sanh.dong_don_gia_gan(kq_gan) if getattr(getattr(conv, "prop", None), "is_rental", False) else ""
        return (f"=== ĐỊNH GIÁ THAM KHẢO: KHÔNG CÓ SỐ ({kq['ly_do']}) ===\n"
                + ("- Chỉ dùng dòng dưới đây, không nêu số nào khác.\n" + dong_da
                   if dong_da else "- Không nêu con số nào. Nói thật là bảng tham khảo chưa có số cho khu / loại này.\n"))

    if kq.get("nguon") == "du_an":
        return (
            f"=== KẾT QUẢ ĐỊNH GIÁ THỊ TRƯỜNG DỰ ÁN ({kq.get('du_an')}) ===\n"
            f"- Mức giá rao bán thị trường hiện tại: {kq.get('mo_ta_gia')}\n"
            "- Nói rõ với khách: Đây là khoảng giá các căn trong dự án đang rao bán trên thị trường để khách tham khảo; "
            "để khách tự so với giá của mình."
        )

    dia_diem = ", ".join(x for x in (duong, phuong, khu_vuc) if x)
    loai_vn = {
        "nha_pho": "Nhà phố / Nhà lẻ",
        "can_ho": "Căn hộ / Chung cư",
        "dat_nen": "Đất nền / Đất thổ cư",
        "biet_thu": "Biệt thự",
        "kho_xuong": "Kho xưởng",
        "mat_bang": "Mặt bằng kinh doanh",
    }.get(kq.get("loai_hinh", "nha_pho"), "BĐS")

    dong_gia_tong = ""
    if kq.get("gia_min") and kq.get("gia_max"):
        g_min_str = tien(kq["gia_min"])
        g_max_str = tien(kq["gia_max"])
        dong_gia_tong = f"- Khoảng giá ước tính ({kq['dien_tich']:g} m²): {g_min_str} – {g_max_str}\n"

    # SRS-5.1zzzzzzz428 (4.5): đủ căn cùng loại đang rao gần tin của khách → dải đơn giá thật từ kho, ưu tiên hơn bảng ước lượng.
    dong_gan = ""
    muc = None
    li = getattr(conv, "active", None) if conv else None
    if engine is not None and li is not None:
        from . import so_sanh
        kq_gan = so_sanh.can_gan(getattr(engine, "_convstore", None), getattr(li, "listing_id", None))
        muc = so_sanh.muc_lech(kq_gan)
        dong_gan = so_sanh.dong_don_gia_gan(kq_gan) + (so_sanh.dong_nhan_xet(muc) if muc else "")

    dong_so_sanh = ""
    if gia_chu > 0 and kq.get("gia_min") and kq.get("gia_max") and not muc:   # kho có mức lệch thì không đối chiếu bảng cứng
        g_chu_str = tien(gia_chu)
        if gia_chu < kq["gia_min"]:
            dong_so_sanh = f"- Đối chiếu: giá khách {g_chu_str} thấp hơn dải tham khảo.\n"
        elif gia_chu > kq["gia_max"]:
            dong_so_sanh = f"- Đối chiếu: giá khách {g_chu_str} cao hơn dải tham khảo.\n"
        else:
            dong_so_sanh = f"- Đối chiếu: giá khách {g_chu_str} nằm trong dải tham khảo.\n"

    return (
        f"=== ĐỊNH GIÁ THAM KHẢO (bảng ước lượng theo vùng, chưa phải giá giao dịch) ===\n"
        f"- Khu vực: {dia_diem}\n"
        f"- Loại hình: {loai_vn}\n"
        f"- Đơn giá rao tham khảo: {kq['don_gia_min']} – {kq['don_gia_max']} triệu/m²\n"
        f"{dong_gia_tong}"
        f"{dong_gan}"
        f"{dong_da}"
        f"{dong_so_sanh}"
        "- LƯU Ý KHI TRẢ LỜI: Nêu số liệu khách quan để khách tham khảo; dòng đối chiếu / nhận xét (nếu có) chỉ nói NHẸ một câu (chủ dự án "
        "12/11, SRS-5.1zzzzzzz429), không đưa con số giá mới, không hứa bán được hay bán nhanh."
    )


def kiem_tra_phap_ly_so_tool(vao: dict[str, Any]) -> str:
    """Kiến thức pháp lý theo khoá `phap_ly.MAC_DINH` (enum của công cụ); khoá lạ → nói chưa có, không đưa mục khác thay (SRS-5.1zzzzzzz559)."""
    d = phap_ly.tra_loi(str(vao.get("chu_de") or "").strip())
    if d is None:
        return "Tài liệu bên em chưa có mục này — nói thật là chưa có, không đoán, không nêu con số; hỏi khách có muốn nối người phụ trách không."
    return (f"=== PHÁP LÝ: {d['tieu_de']} ===\n- Nội dung: {d['tra_loi']}\n- Nguồn: {d['nguon']}\n"
            "- Đây là thông tin tham khảo; hồ sơ cụ thể hỏi văn phòng công chứng hoặc văn phòng đăng ký đất đai.")


def gia_can_dang_noi(conv: Any, engine: Any) -> int:
    """Giá (đồng) căn người rao đang nói tới: đổi giá chữ bằng `parse_vnd` (luật tiền một nguồn), không tự đọc số bằng regex. Không có → 0."""
    gia = str((getattr(getattr(conv, "prop", None), "fields", None) or {}).get("gia") or "").strip()
    doi = getattr(getattr(engine, "_convstore", None), "_ngan_sach_vnd", None)
    if not gia or doi is None:
        return 0
    try:
        return int(doi(gia) or 0)
    except Exception:  # noqa: BLE001 — không đổi được thì coi như chưa có giá, không báo số tiền
        return 0


def tinh_phi_moi_gioi_tool(conv: Any, vao: dict[str, Any], engine: Any = None) -> str:
    """Phí môi giới của người rao: mức theo `Conversation.vai_phi` (đủ tin bán thì tính như môi giới) và chữ một nguồn `prompts.muc_phi`."""
    from .prompts import muc_phi
    vai = getattr(conv, "vai_phi", None) or SellerRole.UNKNOWN
    can_thue = bool(getattr(getattr(conv, "prop", None), "is_rental", False))
    thue = str(vao.get("loai_giao_dich") or ("thue" if can_thue else "ban")) == "thue"
    muc = muc_phi(vai, thue)
    if muc is None:
        return "=== PHÍ MÔI GIỚI ===\n- Khách là chủ đầu tư: phí theo thoả thuận riêng — nói em nối bộ phận hợp tác dự án, không báo con số.\n"
    gia = int(vao.get("gia_vnd") or 0) or (gia_can_dang_noi(conv, engine) if thue == can_thue else 0)
    if thue:
        so = tien(gia * RENTAL_FEE_MONTHS)
    elif vai in SALE_FEE_RATE:
        so = tien(gia * SALE_FEE_RATE[vai])
    else:
        so = f"{tien(gia * SALE_FEE_RATE[SellerRole.CHU_NHA])} nếu là chủ nhà, {tien(gia * SALE_FEE_RATE[SellerRole.MOI_GIOI])} nếu là môi giới"
    return (
        "=== PHÍ MÔI GIỚI (chỉ nói khi khách hỏi mức phí) ===\n"
        f"- Mức phí: {muc}, chỉ thu khi giao dịch thành công — 0 đồng trước (đăng tin, dẫn khách không mất phí)\n"
        + (f"- Với giá {'thuê ' if thue else ''}{tien(gia)}: phí khoảng {so}\n" if gia > 0 else "")
        + "- Trên web công khai hệ thống ẩn số nhà của căn.\n"
    )
