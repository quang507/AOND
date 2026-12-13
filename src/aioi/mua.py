"""Phía người mua trên Supabase (docs/07 SRS-5.1zzzzzzz70; chủ dự án: "đưa 4 việc vào lõi python").

Bot TypeScript cũ ghi bốn việc phía mua; lõi Python trước bản này chỉ hỏi nhu cầu khách, không ghi gì. Máy phía sau đã có trên DB
và chạy theo dòng được ghi — lõi chỉ cần GHI ĐÚNG DÒNG:

- **quan tâm căn** → `rpc/mark_listing_interest(p_codes, p_buyer_id)`: bảng `interests` + tin chuyển "đang quan tâm"; khi căn
  chốt, trigger `listings_bao_can_da_chot` báo những khách đã quan tâm.
- **hẹn xem nhà** → dòng `viewings` (status `proposed`): trigger `viewings_bao_admin_va_email` nhắc admin, mở câu xác nhận lịch.
- **câu khách hỏi mà dữ liệu căn không có** → dòng `info_requests` (source `buyer_ask`): trigger `route_info_request` giao chủ nhà
  (có Zalo, hạn 12 giờ) hoặc admin (hạn 5 giờ), `notify_info_request_escalation` gửi nhắc. Trả lời (chủ nhà trong chat, admin bằng
  "#mã: câu trả lời") → `status = answered` → trigger `info_request_bao_lai_khach` báo lại khách.
- **chốt kèo** → dòng `deals` khi tin chuyển `da_chot` (giá, % phí theo vai người rao).

Ý khách do AI đọc (lượt lập thao tác, khoá `mua` / `tra_loi_khach_hoi`); code chỉ kiểm cụm trích có thật trong tin khách và mã căn
có thật, đang hiện trên web, rồi mới ghi.
"""
from __future__ import annotations

import logging
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any

from .prompts import nhan_o_ngan
from .schema import FACETS, O_NOI_BO, nhan_phap_ly
from .xung_ho import goi_toi as _goi_toi
from . import cau_mau
from .dia_danh import SO_NHA_DAU
from .sdt import GIONG_SDT, SDT_DOC, che_so_ca_nhan

log = logging.getLogger("aioi.mua")

# Link trang chi tiết căn đưa cho khách (SRS-5.1zzzzzzz145). `nhadat.cc` chưa trỏ về web (mọi đường dẫn 404, kiểm 23/10/2026) nên dùng cùng mặc định
# với `lib/format.ts` SITE_URL; đổi tên miền thì đặt biến môi trường AIOI_SITE_URL trong .env lõi máy 146, không sửa chữ ở chỗ khác.
from .web import SITE_URL  # noqa: E402 — một nguồn với phía bán (SRS-5.1zzzzzzz220)

# Trạng thái tin còn hiện cho khách (cùng bộ với `lib/supabase.ts` TRANG_THAI_HIEN).
TRANG_THAI_HIEN = ("dang_ban", "dang_quan_tam", "da_coc")
# Ô pháp lý CÔNG KHAI chủ đã nói (nhóm "phap_ly" của schema.FACETS trừ ô riêng của chủ) — cùng thông tin trang tin hiển thị (SRS-5.1zzzzzzz438).
O_PHAP_LY_CONG_KHAI: tuple[str, ...] = tuple(k for fid, _, keys in FACETS if fid == "phap_ly" for k in keys if k not in O_NOI_BO)
# Cột căn đưa cho model khi tư vấn khách mua — KHÔNG có số nhà (`location_raw`), mô tả gốc (có thể chứa SĐT) hay người bán.
COT_CAN = ("id,code,can_kiem_chung,property_type,deal,street,ward,district,area_m2,price_raw,price_vnd,bedrooms,floors,floors_text,legal_status,has_completion,"
           + "".join(f"{k}:boc_tach->>{k}," for k in O_PHAP_LY_CONG_KHAI)
           + "direction,access_type,alley_width_m,status,project_id,unit_type:boc_tach->>unit_type")   # project_id + mẫu nhà: kế thừa (SRS-283)
_LOAI_MUA_SANG_DB = {"nha_pho": "nha_pho", "nha_cap_4": "nha_cap4", "biet_thu": "biet_thu", "chung_cu": "chung_cu",
                     "can_ho": "chung_cu", "condo": "chung_cu", "dat": "dat", "dat_tho_cu": "dat", "dat_nen": "dat",
                     "phong_tro": "phong_tro", "mat_bang": "mat_bang", "toa_nha": "toa_nha", "chdv": "toa_nha",
                     "kho_xuong": "kho_xuong", "dat_nong_nghiep": "dat_nong_nghiep", "dat_kinh_doanh": "dat_kinh_doanh"}
# Lệnh admin trả lời câu khách hỏi: "#<mã tin>: <câu trả lời>" — cú pháp do hệ thống đặt trong tin nhắc
# (`notify_info_request_escalation`), không phải đoán ý khách. SRS-5.1zzzzzzz552 (audit 25/11 P0): tin có hơn một câu khách chờ thì bot hỏi lại,
# admin nhắn kèm mã câu "#<mã tin>/<4 ký tự>: …" (mã tin có gạch — "BDS-NP-Q7-0039" — nên mã câu đi sau "/").
_LENH_TRA_LOI = re.compile(r"^\s*#\s*([A-Za-z0-9][A-Za-z0-9-]{3,})(?:\s*/\s*([A-Za-z0-9]{4}))?\s*:\s*(.+)$", re.S)


def lenh_tra_loi(text: str) -> tuple[str, str | None, str] | None:
    """`"#ABCD1234: sổ riêng"` → `("ABCD1234", None, "sổ riêng")`; `"#ABCD1234/7f3a: ok"` → `("ABCD1234", "7F3A", "ok")`; sai cú pháp → None."""
    m = _LENH_TRA_LOI.match(text or "")
    if not (m and m.group(3).strip()):
        return None
    return m.group(1).upper(), (m.group(2) or "").upper() or None, m.group(3).strip()


# Mẫu đọc / nhận dãy giống SĐT dựng từ cùng mẫu gốc với bộ che (`sdt.py`, SRS-5.1zzzzzzz317) — đây là NHẬN DIỆN, không phải che.
def tim_sdt(text: str) -> str | None:
    """Số điện thoại di động VN trong lời khách (SRS-5.1zzzzzzz148): chấp nhận cách gõ có khoảng trắng / chấm / gạch và +84; trả dạng 0xxxxxxxxx."""
    for m in SDT_DOC.finditer(text or ""):
        so = re.sub(r"\D", "", m.group(0))
        if so.startswith("84"):
            so = "0" + so[2:].removeprefix("0")   # "+84 0900…" có số 0 thừa (SRS-5.1zzzzzzz317)
        if len(so) == 10 and so[:2] in ("03", "05", "07", "08", "09"):
            return so
    return None


def giong_sdt_sai(text: str) -> bool:
    """Khách gõ một dãy số GIỐNG số điện thoại (đầu 0 / +84, 7–13 số) nhưng `tim_sdt` không nhận — thiếu hoặc thừa chữ số, hoặc sai đầu số
    (SRS-5.1zzzzzzz161, chat chị Ngân 23/10: gõ thiếu một số "070772473", bot vẫn "cảm ơn chị đã gửi số" mà DB không ghi gì)."""
    return tim_sdt(text) is None and bool(GIONG_SDT.search(text or ""))


# SRS-5.1zzzzzzz552 (audit 25/11 P0 phía mua): lời chuyển giữa khách mua và chủ nhà qua bot (câu hỏi → chủ nhà, câu trả lời → khách) che SĐT /
# giấy tờ, email, link và số nhà — hai bên không đổi số để giao dịch ngoài, người lạ không nhờ bot gửi link tới chủ nhà.
_AN = "[đã ẩn]"
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_LINK = re.compile(r"(?i)(?:https?://|www\.)\S+|(?<![\w@.-])(?:[a-z0-9-]+\.)+(?:com|vn|net|org|info|biz|asia|xyz|me|io|ly|link|site|online|"
                   r"shop|store|top|cc|co|app|page|to)(?:/\S*)?(?![\w-])")
_SO_NHA_CHU = re.compile(r"(?i)(?<!\w)(số\s*nhà|nhà\s*số|địa\s*chỉ|đ/c)(\s*[:：]?\s*(?:số\s*)?)\d+[a-z]?(?:\s*/\s*\d+[a-z]?)*(?![\w/])")
_SO_NHA_HEM = re.compile(r"(?i)(?<!\w)(hẻm|hẽm|kiệt|ngõ|ngách|hxh|số)(\s+)\d+[a-z]?(?:/\d+[a-z]?)+(?![\w/])")
# Sau số nhà của căn mà là đơn vị (giá, diện tích, tầng, giờ…) thì không phải số nhà — "12 tỷ" khi căn ở số 12 không bị che.
_DON_VI_SAU = r"(?!\s*(?:tỷ|ty|tr\b|triệu|trieu|nghìn|ngàn|k\b|m\b|m2|m²|mét|phòng|pn\b|wc\b|tầng|lầu|h\b|giờ|g\b|%|năm|tháng|ngày|x\b))"


def che_loi_chuyen(text: str | None, so_nha: str | None = None) -> str:
    """Che lời chuyển giữa khách mua và chủ nhà. `so_nha` = địa chỉ gốc của căn (`location_raw`): số nhà đứng đầu nó bị che ở mọi chỗ trong lời
    (trừ khi theo sau là đơn vị — giá, diện tích, tầng giữ nguyên). Số nhà khác chỉ che khi có chữ dẫn ("số nhà", "địa chỉ", "hẻm 12/3")."""
    if not text:
        return text or ""
    s = che_so_ca_nhan(text, _AN)
    s = _LINK.sub(_AN, _EMAIL.sub(_AN, s))
    s = _SO_NHA_CHU.sub(lambda m: m.group(1) + m.group(2) + _AN, s)
    s = _SO_NHA_HEM.sub(lambda m: m.group(1) + m.group(2) + _AN, s)
    m = SO_NHA_DAU.match(so_nha or "")
    if m and (len(m.group(1)) >= 2 or "/" in m.group(1)):
        s = re.sub(rf"(?<![\w/.,×]){re.escape(m.group(1))}(?![\w/.,]){_DON_VI_SAU}", _AN, s, flags=re.I)
    return s


def _q(s: str) -> str:
    return urllib.parse.quote(str(s), safe="")


_KY_TU_REGEX = re.compile(r"[.+?|${}()*]")
_KHU_SO = re.compile(r"^(?:(q|quận)|(p|phường))\s*\.?\s*0?(\d{1,2})$", re.IGNORECASE)
_KHU_NHO = re.compile(r"^(?:phường|xã|thị trấn|đường|hẻm|khu|dự án)\s", re.IGNORECASE)
_KHU_LON = re.compile(r"^(?:quận|huyện|thành phố|tp|tỉnh)[\s.]", re.IGNORECASE)


def cac_khu(chu: Any) -> list[str]:
    """Ô `khu_vuc` (AI ghi, nhiều khu cách nhau ";") → danh sách tên khu chuẩn — MỘT nguồn cho mọi chỗ tìm căn (SRS-5.1zzzzzzz560): "Q7" / "Q.7" →
    "Quận 7", "Quận Bình Thạnh" → "Bình Thạnh", "đường X" → "X" (cột tin có khi không kèm cấp). Hồ sơ cũ ngăn bằng ",", " / ", "hoặc" vẫn tách;
    "Phường Tân Phong, Quận 7" là MỘT chỗ: giữ cấp nhỏ, riêng phường đánh số ("Phường 5, Quận 8") giữ quận vì quận nào cũng có."""
    ra: list[str] = []
    for cum in re.split(r"[;\n]|\s/\s|\s+hoặc\s+", str(chu or ""), flags=re.IGNORECASE):
        phan: list[str] = []
        for x in cum.split(","):
            p = re.sub(r"\s+", " ", re.sub(r'[%_\\()*"\[\]^]+', " ", x)).strip(" .")
            m = _KHU_SO.match(p)
            if m:
                p = f"{'Quận' if m.group(1) else 'Phường'} {m.group(3)}"
            elif p.isdigit():   # "Quận 1, 3" → số sau theo cấp của khu trước
                p = f"{'Phường' if phan and phan[-1].startswith('Phường ') else 'Quận'} {p}"
            if p:
                phan.append(p)
        lon = [p for p in phan if _KHU_LON.match(p)]
        if lon and any(_KHU_NHO.match(p) for p in phan):
            phan = [p for p in phan if p not in lon and not _KHU_SO.match(p)] or lon
        ra += [re.sub(r"(?i)^(?:(?:quận|huyện)\s+(?=\D)|đường\s+)", "", p) for p in phan]
    return list(dict.fromkeys(ra))[:8]


def mau_khu_tron(khu: list[str]) -> str | None:
    """Mẫu regex (PostgREST `imatch`) khớp TRỌN tên MỘT trong các khu — SRS-5.1zzzzzzz553 (audit 25/11 P1): số không được dính số khác, "Quận 1"
    không ra Quận 10 / 11 / 12 (`ilike *Quận 1*` cũ ra cả ba rồi gắn "đúng khu vực"). Ký tự đặc biệt của regex bọc trong [] — không dùng dấu gạch
    ngược vì PostgREST đọc nó trong chuỗi ngoặc kép là ký tự thoát."""
    if not khu:
        return None
    return "(^|[^0-9])(" + "|".join(_KY_TU_REGEX.sub(lambda m: f"[{m.group(0)}]", k) for k in khu) + ")([^0-9]|$)"


def khu_cua(lead: Any) -> list[str]:
    return cac_khu(getattr(lead, "khu_vuc", None) or (getattr(lead, "fields", {}) or {}).get("khu_vuc"))


_THU = ("thứ Hai", "thứ Ba", "thứ Tư", "thứ Năm", "thứ Sáu", "thứ Bảy", "Chủ nhật")
_GIO_VN = timezone(timedelta(hours=7))


def hom_nay_vn(bay_gio: datetime | None = None) -> str:
    """Bây giờ theo giờ Việt Nam, dạng "thứ Bảy 30/11/2026, 14:05" — cho AI đổi chữ giờ hẹn ("15h thứ 7") ra ngày giờ cụ thể."""
    t = (bay_gio or datetime.now(timezone.utc)).astimezone(_GIO_VN)
    return f"{_THU[t.weekday()]} {t:%d/%m/%Y}, {t:%H:%M}"


def luc_xem_iso(chu: Any, bay_gio: datetime | None = None) -> str | None:
    """Ngày giờ buổi xem AI đọc ra ("YYYY-MM-DD HH:MM", giờ Việt Nam) → ISO có múi giờ — SRS-5.1zzzzzzz553 (audit 25/11 P2: không có nhắc hỏi
    cảm nhận sau xem). Sai dạng, không sau bây giờ hoặc xa quá 60 ngày → None (thà không hỏi còn hơn hỏi sai lúc)."""
    s = str(chu or "").strip()
    if not s[:1].isdigit():
        return None
    try:
        t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    t = (t.replace(tzinfo=_GIO_VN) if t.tzinfo is None else t).astimezone(_GIO_VN)
    hien = (bay_gio or datetime.now(timezone.utc)).astimezone(_GIO_VN)
    return t.isoformat() if hien < t <= hien + timedelta(days=60) else None   # lịch chốt TRƯỚC buổi xem: giờ đã qua là AI đọc nhầm ngày


_SO_NHA_RE = re.compile(r"^\s*(?:số\s*)?(\d+[a-z]?(?:/\d+[a-z]?)*)\b", re.IGNORECASE)


def khoa_nha(street: Any, ward: Any, dia_chi: Any) -> str | None:
    """Khoá "cùng một căn nhà" giữa các tin (SRS-5.1zzzzzzz278): số nhà (đầu ô `dia_chi`) + tên đường + phường, bỏ dấu. Hai người bán / hai
    môi giới rao cùng một nhà là hai tin khác mã — khách mua không được nghe giới thiệu lại như căn mới. Thiếu số nhà hoặc tên đường → None
    (cùng đường chưa chắc cùng nhà, không gộp)."""
    from .dia_danh import bo_dau, ten_tran
    m = _SO_NHA_RE.match(str(dia_chi or ""))
    duong = re.sub(r"^(duong|d\.)\s*", "", bo_dau(str(street or "")).strip())
    if not (m and duong):
        return None
    duong = re.sub(r"\s+", " ", duong)
    return f"{m.group(1).lower()}|{duong}|{ten_tran(str(ward or ''))}"


def bo_can_trung_nha(can: list[dict], khoa: dict[str, str | None], da_co: set[str] | None = None) -> list[dict]:
    """Bỏ căn có `khoa_nha` trùng căn đứng trước trong danh sách hoặc trùng `da_co` (khoá các căn khách đã nghe giới thiệu / đã chê)."""
    thay = set(da_co or ())
    ra = []
    for c in can:
        k = khoa.get(str(c.get("id")))
        if k and k in thay:
            continue
        if k:
            thay.add(k)
        ra.append(c)
    return ra


def _so_dau(v: Any) -> float | None:
    """Số đầu tiên trong chữ ("2PN" → 2, "60m2" → 60, "3,5" → 3.5); không có → None."""
    m = re.search(r"\d+(?:[.,]\d+)?", str(v or ""))
    return float(m.group(0).replace(",", ".")) if m else None


def _can_xe_hoi(lead_or_fields: Any) -> bool:
    """Khách mua CẦN xe hơi vào được — AI đọc theo nghĩa, trả ô `can_xe_hoi` = "co" / "khong" (SRS-5.1zzzzzzz320). Bản trước coi mọi câu không
    mở bằng "không" là cần: "chưa cần", "xe máy là được", "tùy" đều bị lọc mất căn hẻm nhỏ."""
    f = lead_or_fields if isinstance(lead_or_fields, dict) else (getattr(lead_or_fields, "fields", {}) or {})
    return str(f.get("can_xe_hoi") or "").strip().lower() == "co"


# Ô nhu cầu mang NGHĨA (khách tả bằng lời) — những ô này mới đáng nhúng; số / khu vực / giá đã lọc hoặc tính điểm bằng cột.
_O_NGHIA = ("moi_truong_song", "thanh_vien", "noi_lam_viec", "muc_dich", "tien_ich_mong_muon")

# Loại tiện ích quanh căn (SRS-5.1zzzzzzz179 mục 2) — CÙNG 5 loại `geocode-listings` ghi vào `listings.tien_ich_gan` từ Overpass
# (`_shared/geocode.ts` loaiTuTags). Mã → nhãn đọc cho khách. AI bóc tách trả THẲNG mã trong ô `loai_tien_ich` (audit Đợt 3, AU-08,
# SRS-5.1zzzzzzz320) — bản trước dò chữ khách: "môi trường yên tĩnh" thành `truong_hoc`, "gần chỗ làm" thành `cho`. Thêm loại = thêm ở cả
# geocode.ts, đây và enum của ô `loai_tien_ich` (prompts).
TIEN_ICH_LOAI: dict[str, str] = {
    "truong_hoc": "trường học",
    "benh_vien": "bệnh viện",
    "cho": "chợ",
    "sieu_thi": "siêu thị",
    "cong_vien": "công viên",
}


def _so_tang(lead: Any) -> int | None:
    """Số tầng khách muốn (cột `listings.floors` tính cả trệt, không tính lửng) — AI ghi con số vào `so_tang_mong_muon`. None = khách không nói."""
    n = _so_dau((getattr(lead, "fields", {}) or {}).get("so_tang_mong_muon"))
    return int(n) if n and 1 <= n <= 30 else None


def khoang_dien_tich(lead: Any) -> tuple[float | None, float | None]:
    """Diện tích khách muốn (min, max) m² — SRS-5.1zzzzzzz286: AI đọc nghĩa ra `dien_tich_tu` / `dien_tich_den` ("dưới 80m²" → max 80, bản
    cũ lấy số đầu của chữ nên thành TỐI THIỂU 80). Chưa có hai ô đó (hồ sơ cũ) → số đầu của `dien_tich_mong_muon` làm min như trước."""
    f = getattr(lead, "fields", {}) or {}
    tu, den = _so_dau(f.get("dien_tich_tu")), _so_dau(f.get("dien_tich_den"))
    if tu is None and den is None:
        return _so_dau(f.get("dien_tich_mong_muon")), None
    if tu and den and tu > den:
        tu, den = den, tu
    return tu or None, den or None


# Ô một bộ nhu cầu ghi xuống DB (`buyers.preferences` = bộ đang nói; `buyer_needs.preferences` = từng bộ) — SRS-5.1zzzzzzz286.
O_NHU_CAU_GHI = ("loai_giao_dich", "loai_bds", "ngan_sach", "khu_vuc", "so_phong_ngu", "yeu_cau_xe_hoi", "huong", "muc_dich", "tien_do_mua",
                 "vay_ngan_hang", "moi_truong_song", "thanh_vien", "noi_lam_viec", "dien_tich_mong_muon", "thang_may", "nguoi_quyet_dinh",
                 "so_tang_mong_muon", "tien_ich_mong_muon", "loai_tien_ich", "can_xe_hoi", "nhu_cau", "ngan_sach_tu", "ngan_sach_den", "dien_tich_tu", "dien_tich_den")


def nhu_cau_cua(lead: Any) -> dict[str, Any]:
    """Các ô có giá trị của một bộ nhu cầu (thuộc tính `BuyerLead` trước, rồi `fields`); khoá nội bộ `_…` không ghi."""
    if lead is None:
        return {}
    f = getattr(lead, "fields", {}) or {}
    ra: dict[str, Any] = {}
    for k in O_NHU_CAU_GHI:
        v = getattr(lead, k, None) or f.get(k)
        if v:
            ra[k] = v
    return ra


def nhan_nhu_cau(lead: Any) -> str:
    """Nhãn bộ nhu cầu (AI đọc: "mua ở", "đầu tư", "cho con"…); chưa đặt nhãn thì mượn mục đích."""
    f = getattr(lead, "fields", {}) or {}
    return str(f.get("nhu_cau") or getattr(lead, "muc_dich", None) or f.get("muc_dich") or "").strip()


def nhan_tu_du_lieu(lead: Any) -> str:
    """Nhãn cho bộ khách chưa đặt tên, dựng từ chính dữ liệu bộ đó ("nhà phố Quận 5") — để khối BỘ NHU CẦU có tên AI gọi lại được (SRS-291)."""
    f = getattr(lead, "fields", {}) or {}
    g = lambda k: str(getattr(lead, k, None) or f.get(k) or "").strip()   # noqa: E731
    loai = _TEN_LOAI.get(_LOAI_MUA_SANG_DB.get(g("loai_bds").lower(), ""), "") or g("loai_bds")
    return " ".join(x for x in (loai, g("khu_vuc")) if x)[:40] or "nhu cầu trước"


def _tom_nhu_cau(lead: Any) -> str:
    phan = [str(nhu_cau_cua(lead).get(k) or "") for k in ("loai_giao_dich", "loai_bds", "khu_vuc", "ngan_sach", "so_phong_ngu")]
    thoi = " (khách đã THÔI tìm bộ này)" if (getattr(lead, "fields", {}) or {}).get("_thoi_tim") else ""
    return (", ".join(p for p in phan if p) or "chưa nêu gì") + thoi


def khoi_nhu_cau(dang_noi: Any, khac: list) -> str:
    """Khối (sau RANH_GIOI_CACHE) kể các bộ nhu cầu của khách — AI lập thao tác ghi `buyer_lead.nhu_cau` đúng nhãn đã có, lời đáp biết khách
    đang tìm cho bộ nào (SRS-5.1zzzzzzz286). Khách mới có một bộ chưa nhãn thì vẫn kể (để AI biết khi nào là bộ MỚI)."""
    if dang_noi is None:
        return ""
    # Chữ giữ chỗ "chưa đặt nhãn" từng bị AI chép thành nhu cầu của khách (chủ dự án 03/11, SRS-5.1zzzzzzz375) — chưa có nhãn thì bỏ trống.
    _nh = lambda l: f"«{nhan_nhu_cau(l)}» — " if nhan_nhu_cau(l) else ""
    dong = [f"- ĐANG NÓI: {_nh(dang_noi)}{_tom_nhu_cau(dang_noi)}"]
    dong += [f"- ĐÃ CẤT: {_nh(l)}{_tom_nhu_cau(l)}" for l in khac or []]
    return ("\nBỘ NHU CẦU CỦA KHÁCH (một khách có thể tìm nhiều căn cho mục đích / người khác nhau; mỗi bộ có khu vực, ngân sách riêng):\n"
            + "\n".join(dong) + "\n")


def loai_tien_ich(lead: Any) -> list[str]:
    """Mã loại tiện ích khách muốn gần — AI đọc theo nghĩa, trả mã vào ô `loai_tien_ich` ("cho, truong_hoc"); code chỉ lọc mã hợp lệ và xếp
    theo bảng, không đọc chữ khách (SRS-5.1zzzzzzz320). Rỗng = không lọc."""
    f = getattr(lead, "fields", {}) or {}
    ma = {x.strip() for x in re.split(r"[,;\s]+", str(f.get("loai_tien_ich") or "")) if x.strip()}
    return [m for m in TIEN_ICH_LOAI if m in ma]


def _chu_nhu_cau(lead: Any) -> str:
    """Câu tả nhu cầu để so nghĩa ("yên tĩnh. ông bà. ở"); rỗng nếu khách chưa tả gì — khi đó không nhúng."""
    f = getattr(lead, "fields", {}) or {}
    phan = [str(getattr(lead, k, None) or f.get(k) or "").strip() for k in _O_NGHIA]
    phan.append(str(getattr(lead, "notes", "") or "").strip())
    return ". ".join(p for p in phan if p)


# SRS-5.1zzzzzzz254 (chủ dự án 28/10: "em xin chủ nhà ảnh … cái này cần thiết"): khách mua xin ảnh mà căn chưa có / đã gửi đủ → câu hỏi chủ
# nhà đi đường `info_requests` sẵn có (chủ nhà 12 giờ, quá hạn admin; chủ nhà được nhắn qua `notify_info_request_escalation`). Chủ nhà gửi ảnh
# vào chat → lõi đặt câu này `answered` (`tra_loi_xin_anh`) → trigger `info_request_bao_lai_khach` đẻ nhắc `followup` → `gui_nhac` báo khách.
XIN_THEM_ANH = "Khách xin thêm ảnh thực tế của căn"
TRAN_CAU_HOI_NGAY = 10   # SRS-5.1zzzzzzz552: câu một khách mua gửi chủ nhà trong 24 giờ — chặn người lạ nhờ bot rải tin tới mọi chủ nhà


class KhoNguoiMua:
    """Trộn vào `SupabaseConversationStore` (dùng `_get` / `_post` / `_patch` / `_request` / `is_configured` của nó)."""

    _buyer_cache: dict[str, str]

    # --- Khách mua ------------------------------------------------------------------------------------------------
    def khach_mua(self, user_key: str, ten: str | None = None, nhu_cau: dict[str, Any] | None = None) -> str | None:
        """id dòng `buyers` của khách (tạo nếu chưa có); ghi nhu cầu vào `preferences`. Lỗi mạng → None (không ghi việc gì)."""
        if not (self.is_configured and user_key):
            return None
        cache = self.__dict__.setdefault("_buyer_cache", {})
        try:
            bid = cache.get(user_key)
            if not bid:
                rows = self._get(f"buyers?zalo_user_id=eq.{_q(user_key)}&select=id,name")
                ten_zalo = ten or self._ten_ban_neu_co(user_key)   # SRS-5.1zzzzzzz149: một Zalo một tên — dùng tên Zalo của khách
                if rows:
                    bid = rows[0]["id"]
                    if ten_zalo and str(rows[0].get("name") or "").startswith("Khách Zalo"):
                        self._patch(f"buyers?id=eq.{bid}", {"name": ten_zalo})
                else:
                    try:
                        tao = self._post("buyers", {"zalo_user_id": user_key, "name": ten_zalo or f"Khách Zalo {user_key[-4:]}"})
                        bid = tao[0]["id"] if tao else None
                    except Exception as e:  # noqa: BLE001
                        # SRS-5.1zzzzzzz230 (ban-thu-ban 27/10: khách mới nhắn tin đầu "muốn nói chuyện với nhân viên" — luồng lưu nền và
                        # luồng báo cần người cùng tạo dòng `buyers`, luồng thua nhận 409 và trả None nên cờ cần người không bật): dòng đã có
                        # thì đọc lại, cùng cách `_get_or_create_seller` (SRS-5.1zzzzzzz143).
                        lai = self._get(f"buyers?zalo_user_id=eq.{_q(user_key)}&select=id")
                        if not lai:
                            raise e
                        bid = lai[0]["id"]
                if bid:
                    cache[user_key] = bid
            if bid and nhu_cau:
                self._patch(f"buyers?id=eq.{bid}", {"preferences": nhu_cau})
            return bid
        except Exception as e:  # noqa: BLE001
            log.warning("khach_mua lỗi: %s", e)
            return None

    def ghi_nhu_cau(self, buyer_id: str, dang_noi: Any, khac: list | None = None) -> bool:
        """Mỗi bộ nhu cầu của khách một dòng `buyer_needs` (SRS-5.1zzzzzzz286): chữ khách nói + số sàn / trần ngân sách, diện tích. Ghi đè theo
        (khách, `lead_id`); bộ không đổi so với lần ghi trước thì không gọi DB. Lỗi → False (không chặn lượt chat)."""
        dong = []
        for lead, noi in [(dang_noi, True)] + [(l, False) for l in khac or []]:
            if lead is None:
                continue
            gmin, gmax = self.khoang_gia(lead)
            dmin, dmax = khoang_dien_tich(lead)
            dong.append({"buyer_id": buyer_id, "lead_id": str(lead.lead_id), "nhan": nhan_nhu_cau(lead) or None,
                         "loai_giao_dich": "thue" if getattr(lead, "loai_giao_dich", "mua") == "thue" else "mua",
                         "preferences": nhu_cau_cua(lead), "gia_min": gmin, "gia_max": gmax, "dien_tich_min": dmin,
                         "dien_tich_max": dmax, "dang_noi": noi, "dang_tim": not (getattr(lead, "fields", {}) or {}).get("_thoi_tim")})
        if not (self.is_configured and buyer_id and dong):
            return False
        nho = self.__dict__.setdefault("_nho_nhu_cau", {})
        dau = repr(dong)
        if nho.get(buyer_id) == dau:
            return True
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        try:
            self._request("POST", "buyer_needs?on_conflict=buyer_id,lead_id", data=[{**d, "updated_at": now} for d in dong],
                          prefer="resolution=merge-duplicates,return=minimal")
        except Exception as e:  # noqa: BLE001
            log.warning("ghi_nhu_cau lỗi: %s", e)
            return False
        if len(nho) > 500:
            nho.clear()
        nho[buyer_id] = dau
        return True

    def _ten_ban_neu_co(self, user_key: str) -> str | None:
        """Tên thật của khách ở dòng `sellers` (nếu đã có và không phải tên giữ chỗ "Khách Zalo ####") — để dòng mua dùng cùng tên."""
        try:
            rows = self._get(f"sellers?zalo_user_id=eq.{_q(user_key)}&select=name")
        except Exception:  # noqa: BLE001
            return None
        ten = str((rows[0].get("name") if rows else "") or "").strip()
        return ten if ten and not ten.startswith("Khách Zalo") else None

    # --- Căn cho khách ----------------------------------------------------------------------------------------------
    def can_theo_ma(self, ma: list[str]) -> list[dict]:
        """Căn có mã (code / legacy_code) trong danh sách VÀ đang hiện cho khách."""
        ma = [m.strip().upper().lstrip("#") for m in ma if m and m.strip()][:5]
        if not (self.is_configured and ma):
            return []
        ds = ",".join(_q(m) for m in ma)
        hien = ",".join(TRANG_THAI_HIEN)
        try:
            can = self._get(f"listings?or=(code.in.({ds}),legacy_code.in.({ds}))&status=in.({hien})&select={COT_CAN}")
        except Exception as e:  # noqa: BLE001
            log.warning("can_theo_ma lỗi: %s", e)
            return []
        self._gan_so_anh(can)
        return can

    def du_an_theo_khu(self, khu: str, toi_da: int = 8) -> list[dict]:
        """Khách mua hỏi "quận X có dự án gì" (SRS-5.1zzzzzzz250, chủ dự án 28/10: "có địa chỉ hết rồi mà"): dự án trong kho chung `projects`
        có quận / phường khớp TRỌN tên khu (regex chặn số dính liền — "Quận 1" không ra Quận 10, 11, 12), ưu tiên trước, kèm số căn đang hiện.
        SRS-5.1zzzzzzz497: khu cũng có thể là TÊN ĐƯỜNG — khớp cả địa chỉ dự án (`location_raw`), cho cả bên mua lẫn bên bán ("đường X có chung cư
        nào"); đo 14/11: thêm địa chỉ không làm rộng kết quả tra theo quận (Quận 1: 87 = 87, Quận 5: 28 = 28)."""
        k = re.sub(r"\s+", " ", re.sub(r'[*%,()&"\\]', " ", khu or "")).strip()
        if not (self.is_configured and len(k) >= 2):
            return []
        mau = _q(f"(^|[^0-9]){re.escape(k)}([^0-9]|$)")
        cot = "id,name,district,ward,province,status_text,unit_types"
        try:
            from .chu import bo_dau
            bd = bo_dau(k)
            la_tp = any(p in bd for p in ("tp hcm", "tp.hcm", "ho chi minh", "hcm", "sai gon", "toan thanh pho", "toan tp"))
            if la_tp:
                ds = self._get(f"projects?province=ilike.{_q('*Hồ Chí Minh*')}&select={cot}&order=priority.asc.nullslast,name.asc&limit={toi_da}")
            else:
                ds = self._get(f'projects?or=(district.imatch."{mau}",ward.imatch."{mau}",location_raw.imatch."{mau}")&select={cot}'
                               f"&order=priority.asc.nullslast,name.asc&limit={toi_da}")
            if not ds and not la_tp:
                ds = self._du_an_gan_duong(k, cot, toi_da)
            if not ds:
                return []
            hien = ",".join(TRANG_THAI_HIEN)
            tin = self._get(f"listings?project_id=in.({','.join(str(d['id']) for d in ds)})&status=in.({hien})&select=project_id")
        except Exception as e:  # noqa: BLE001 — bot nói thật là chưa tra được, không đoán
            log.warning("du_an_theo_khu lỗi: %s", e)
            return []
        dem: dict[str, int] = {}
        for t in tin or []:
            dem[str(t.get("project_id"))] = dem.get(str(t.get("project_id")), 0) + 1
        return [{**d, "so_can": dem.get(str(d["id"]), 0)} for d in ds]

    def _du_an_gan_duong(self, ten: str, cot: str, toi_da: int, ban_kinh: float = 800.0) -> list[dict]:
        """SRS-5.1zzzzzzz499 (anh Luận 14/11 "Có chung cư ở TBT không?"): nhiều dự án ghi địa chỉ chỉ tới phường ("Phường 1, Quận 5") nên tra
        theo chữ ra 0. Lấy toạ độ đường trong bảng `duong` (một điểm mỗi đoạn đường / phường), rồi dự án trong bán kính `ban_kinh` m CÙNG QUẬN
        với đoạn đó — lọc quận vì nhiều dự án tỉnh khác bị gán nhầm toạ độ giữa thành phố (đo 14/11: dự án Trảng Bom nằm ngay Quận 10).
        Mỗi dòng kèm `cach_m` (làm tròn 50 m) và `gan_duong` = quận của đoạn đường. Chỉ ĐỌC; lỗi mạng → []."""
        import math
        from .chu import bo_dau
        kd = re.sub(r"^(duong|d\.)\s+", "", re.sub(r"\s+", " ", bo_dau(ten).lower()).strip())
        if len(kd) < 4:
            return []

        def quan(s: Any) -> str:
            return re.sub(r"^(quan|huyen|thanh pho|tp\.?|thi xa)\s+", "", re.sub(r"\s+", " ", bo_dau(str(s or "")).lower()).strip())
        try:
            diem = [p for p in self._get(f"duong?ten_khong_dau=ilike.{_q(kd)}&loai=eq.duong&lat=not.is.null&select=quan_cu,lat,lng&limit=30")
                    if quan(p.get("quan_cu"))]
            if not diem:
                return []
            o = ",".join(f"and(lat.gte.{float(p['lat']) - .008},lat.lte.{float(p['lat']) + .008},"
                         f"lng.gte.{float(p['lng']) - .008},lng.lte.{float(p['lng']) + .008})" for p in diem)
            ung = self._get(f"projects?or=({o})&select={cot},lat,lng&limit=300")
        except Exception as e:  # noqa: BLE001
            log.warning("du_an_gan_duong lỗi: %s", e)
            return []
        gan: dict[str, dict] = {}
        for p in diem:
            la, lo, q = float(p["lat"]), float(p["lng"]), quan(p.get("quan_cu"))
            for d in ung or []:
                if d.get("lat") is None or quan(d.get("district")) != q:
                    continue
                m = 111320 * math.hypot(float(d["lat"]) - la, (float(d["lng"]) - lo) * math.cos(math.radians(la)))
                khoa = str(d["id"])
                if m <= ban_kinh and (khoa not in gan or m < gan[khoa]["cach_m"]):
                    gan[khoa] = {**{k: v for k, v in d.items() if k not in ("lat", "lng")}, "cach_m": max(50, round(m / 50) * 50),
                                 "gan_duong": str(p.get("quan_cu") or "")}
        return sorted(gan.values(), key=lambda x: x["cach_m"])[:toi_da]

    def can_trong_du_an(self, project_id: str, thue: bool = False, toi_da: int = 5, user_key: str = "") -> list[dict]:
        """Căn ĐANG HIỆN trong một dự án (tin rao nối `project_id`), mới cập nhật trước — "bảng căn còn bán" (SRS-5.1zzzzzzz250). `user_key` = khách
        đang hỏi: bỏ căn khách đã chê / chính khách rao (SRS-5.1zzzzzzz560)."""
        if not (self.is_configured and project_id):
            return []
        hien = ",".join(TRANG_THAI_HIEN)
        try:
            can = self._get(f"listings?project_id=eq.{_q(project_id)}&status=in.({hien})&deal=eq.{'cho_thue' if thue else 'ban'}"
                            f"&select={COT_CAN},unit_code&order=updated_at.desc&limit={toi_da}")
        except Exception as e:  # noqa: BLE001
            log.warning("can_trong_du_an lỗi: %s", e)
            return []
        bo = self.can_khong_hop(user_key)
        can = [c for c in can if c.get("id") not in bo]
        self._gan_so_anh(can)
        return can

    def _so_anh_theo_ma(self, ma: list[str]) -> dict[str, int] | None:
        """Số ảnh công khai của từng căn, đếm từ view `listing_photos_v` — CHÍNH nguồn ảnh gửi kèm (`anh_can`). None = không đọc được: lúc đó
        không khẳng định căn có hay không có ảnh (SRS-5.1zzzzzzz168 — bot từng hứa "ảnh em gửi ngay" cho căn chưa có ảnh nào)."""
        ma = [str(m) for m in ma if m]
        if not ma:
            return {}
        try:
            dong = self._get(f"listing_photos_v?code=in.({','.join(_q(m) for m in ma)})&select=code")
        except Exception as e:  # noqa: BLE001 — ảnh là phần thêm
            log.warning("đếm ảnh căn lỗi: %s", e)
            return None
        dem = {m: 0 for m in ma}
        for d in dong or []:
            c = str(d.get("code") or "")
            if c in dem:
                dem[c] += 1
        return dem

    def _gan_so_anh(self, can: list[dict]) -> None:
        dem = self._so_anh_theo_ma([c.get("code") for c in can])
        if dem is not None:
            for c in can:
                c["_so_anh"] = dem.get(str(c.get("code")), 0)

    # --- Công cụ tìm nhà (SRS-5.1zzzzzzz138) -------------------------------------------------------------------------------
    def can_phu_hop(self, lead: Any, toi_da: int = 3, loai_tru: set[str] | None = None) -> list[dict]:
        """Căn gợi ý cho khách: `tim_nha` (lọc cứng bán / thuê / loại / giá, điểm mềm khu vực / diện tích / phòng ngủ / xe hơi + vector).
        Hàm DB lỗi / chưa có thì về cách lọc cứng cũ — bot không mất rổ hàng. `loai_tru` = id căn không đưa cho khách này (`can_khong_hop`)."""
        if not self.is_configured or lead is None or not co_tieu_chi(lead) or self.ngan_sach_chua_ro(lead):
            return []   # SRS-5.1zzzzzzz146 / 214: chưa đủ khu vực + ngân sách thì không đoán căn — hỏi trước; SRS-553: ngân sách chưa ra số cũng vậy
        loai_tru = set(loai_tru or ())
        try:
            can = self.tim_nha(lead, toi_da + 2, loai_tru)
        except Exception as e:  # noqa: BLE001
            log.warning("tim_nha lỗi, về lọc cứng: %s", e)
            can = self._can_phu_hop_loc_cung(lead, toi_da + len(loai_tru) + 2)
        can = [c for c in can if c.get("id") not in loai_tru]
        # SRS-5.1zzzzzzz278: hai tin cùng một căn nhà (khác người rao) chỉ đưa một; căn trùng nhà với căn khách đã chê cũng bỏ.
        khoa = self.khoa_nha_theo_id([str(c.get("id")) for c in can] + list(loai_tru))
        da_che = {khoa[i] for i in loai_tru if khoa.get(i)}
        return bo_can_trung_nha(can, khoa, da_che)[:toi_da]

    def khoa_nha_theo_id(self, ids: list[str]) -> dict[str, str | None]:
        """id tin → `khoa_nha` (số nhà + đường + phường) — SRS-5.1zzzzzzz278. Lỗi đọc → rỗng (thà gợi trùng một căn còn hơn câm)."""
        ids = [i for i in dict.fromkeys(ids) if i][:100]
        if not (self.is_configured and ids):
            return {}
        try:
            rows = self._get(f"listings?id=in.({','.join(_q(i) for i in ids)})&select=id,street,ward,dia_chi:boc_tach->>dia_chi")
        except Exception as e:  # noqa: BLE001
            log.warning("khoa_nha_theo_id lỗi: %s", e)
            return {}
        return {str(r.get("id")): khoa_nha(r.get("street"), r.get("ward"), r.get("dia_chi")) for r in rows if r.get("id")}

    def _id_khach(self, user_key: str) -> str | None:
        """buyers.id của Zalo này nếu ĐÃ có (không tạo dòng `buyers`)."""
        bid = self.__dict__.setdefault("_buyer_cache", {}).get(user_key)
        if not bid:
            rows = self._get(f"buyers?zalo_user_id=eq.{_q(user_key)}&select=id")
            bid = rows[0]["id"] if rows else None
        return bid

    def can_khong_hop(self, user_key: str) -> set[str]:
        """id các căn không đưa cho khách này: căn khách đã CHÊ (`interests.trang_thai = khong_hop`, SRS-5.1zzzzzzz175) và căn CHÍNH KHÁCH đang rao
        (SRS-5.1zzzzzzz560: một Zalo vừa bán vừa mua). Nhớ 60 giây theo khách; lỗi mạng → rỗng (thà gợi lại một căn còn hơn câm)."""
        if not (self.is_configured and user_key):
            return set()
        nho = self.__dict__.setdefault("_nho_khong_hop", {})
        hien = time.time()
        if user_key in nho and hien - nho[user_key][0] < 60:
            return nho[user_key][1]
        ra: set[str] = set()
        try:
            ra = {r["id"] for r in self._get(f"listings?select=id,sellers!listings_seller_id_fkey!inner(zalo_user_id)"
                                             f"&sellers.zalo_user_id=eq.{_q(user_key)}&limit=200") or [] if r.get("id")}
            bid = self._id_khach(user_key)
            if bid:
                ra |= {r["listing_id"] for r in self._get(f"interests?buyer_id=eq.{bid}&trang_thai=eq.khong_hop&select=listing_id")
                       if r.get("listing_id")}
        except Exception as e:  # noqa: BLE001
            log.warning("can_khong_hop lỗi: %s", e)
        if len(nho) > 500:
            nho.clear()
        nho[user_key] = (hien, ra)
        return ra

    def tim_nha(self, lead: Any, toi_da: int = 3, loai_tru: set[str] | None = None) -> list[dict]:
        """MỘT lượt gọi DB. Quota: chỉ nhúng khi khách có lời tả nhu cầu (yên tĩnh, ông bà…); nhúng nhớ theo chữ; kết quả nhớ 60 giây."""
        f = getattr(lead, "fields", {}) or {}
        san, ns = self.khoang_gia(lead)
        tham_so = {
            "p_deal": "cho_thue" if getattr(lead, "loai_giao_dich", "mua") == "thue" else "ban",
            "p_loai": _LOAI_MUA_SANG_DB.get(str(getattr(lead, "loai_bds", None) or f.get("loai_bds") or "").strip().lower()),
            "p_gia_max": self._gia_toi_da(lead),
            "p_khu": "; ".join(khu_cua(lead)) or None,   # SRS-5.1zzzzzzz560: nhiều khu, khớp khu nào cũng là đúng khu
            "p_dt_min": khoang_dien_tich(lead)[0],
            "p_pn_min": (int(_so_dau(getattr(lead, "so_phong_ngu", None) or f.get("so_phong_ngu")) or 0) or None),
            "p_xe_hoi": _can_xe_hoi(lead),
            "p_limit": toi_da,
            "p_tien_ich": loai_tien_ich(lead) or None,   # SRS-5.1zzzzzzz179: loại tiện ích khách muốn gần (≤ 1 km, cộng điểm)
            "p_tang_min": _so_tang(lead),                # SRS-5.1zzzzzzz262: số tầng khách muốn (tính cả trệt, cộng điểm)
            "p_gia_min": int(san * SAN_NOI) if san else None,   # SRS-5.1zzzzzzz560: lọc sàn TRONG DB — lọc sau khi DB cắt còn 5 căn thì có thể ra rỗng
            "p_loai_tru": sorted(loai_tru or ()) or None,
        }
        tham_so["p_vec"] = self._vec_nhu_cau(lead)
        khoa = repr(sorted((k, v) for k, v in tham_so.items() if k != "p_vec")) + "|" + _chu_nhu_cau(lead)
        nho = self.__dict__.setdefault("_nho_tim_nha", {})
        hien = time.time()
        if khoa in nho and hien - nho[khoa][0] < 60:
            return nho[khoa][1]
        kq = self._request("POST", "rpc/tim_nha", data=tham_so)
        can: list[dict] = []
        for r in kq if isinstance(kq, list) else []:
            c = dict(r.get("can") or {})
            c["_ly_do"] = r.get("ly_do") or ""
            can.append(c)
        # SRS-5.1zzzzzzz145: `tim_nha` nới trần giá 20 % nhưng giá không là điểm — căn vượt ngân sách có thể đứng TRÊN căn đúng ngân sách
        # (chat thử 23/10: "dưới 6 tỷ" → 6,2 tỷ xếp trước 5,5 tỷ). Đánh dấu mức vượt và xếp căn đúng ngân sách lên trước (sắp ổn định).
        if ns:
            for c in can:
                g = c.get("price_vnd")
                if isinstance(g, (int, float)) and g > ns:
                    c["_vuot_ngan_sach"] = max(1, round((g / ns - 1) * 100))
            can.sort(key=lambda c: 1 if c.get("_vuot_ngan_sach") else 0)
        danh_dau_lech(can, lead)
        self._gan_so_anh(can)
        if len(nho) > 200:
            nho.clear()
        nho[khoa] = (hien, can)
        return can

    def _ngan_sach_vnd(self, ns: str) -> int | None:
        """Ngân sách khách nêu (đồng) — `parse_vnd` là hàm cố định của DB nên nhớ theo chữ (khỏi gọi mỗi lượt)."""
        ns = ns.strip()
        if not ns:
            return None
        nho = self.__dict__.setdefault("_nho_parse_vnd", {})
        if ns not in nho:
            try:
                nho[ns] = self._request("POST", "rpc/parse_vnd", data={"p": ns})
            except Exception as e:  # noqa: BLE001
                log.warning("parse_vnd lỗi: %s", e)
                return None
        v = nho[ns]
        return int(v) if isinstance(v, (int, float)) and v > 0 else None

    def ngan_sach_chua_ro(self, lead: Any) -> bool:
        """Khách nêu ngân sách CÓ SỐ mà không đọc ra tiền (thiếu đơn vị — "tầm 5", "5-6": số dưới 500 nghìn bị bỏ) — SRS-5.1zzzzzzz553 (audit
        25/11 P2): bản trước vẫn tìm căn KHÔNG trần giá (khách nhắm 5 tỷ được đưa căn 20 tỷ). Nay chưa tìm; lời đáp hỏi lại đơn vị. Ngân sách
        không có số ("linh hoạt", "chưa biết") thì không chặn — tìm như trước; `parse_vnd` lỗi mạng (không nhớ kết quả) cũng không chặn."""
        if lead is None:
            return False
        f = getattr(lead, "fields", {}) or {}
        co_so = [c for c in (str(getattr(lead, k, None) or f.get(k) or "").strip() for k in ("ngan_sach", "ngan_sach_tu", "ngan_sach_den"))
                 if re.search(r"\d", c)]
        if not co_so or self.khoang_gia(lead) != (None, None):
            return False
        nho = self.__dict__.get("_nho_parse_vnd", {})
        return all(c in nho for c in co_so)

    def _gia_toi_da(self, lead: Any) -> int | None:
        """Trần giá (đồng) đưa vào `tim_nha`: mức trần ngân sách nới 20 %. Khách chỉ nêu sàn ("từ 8 tỷ") → không trần."""
        v = self.khoang_gia(lead)[1]
        return int(v * 1.2) if v else None

    def khoang_gia(self, lead: Any) -> tuple[int | None, int | None]:
        """Ngân sách (sàn, trần) bằng đồng — SRS-5.1zzzzzzz286. AI đọc NGHĨA ra cụm `ngan_sach_tu` / `ngan_sach_den` ("dưới 6 tỷ" → trần,
        "từ 8 tỷ trở lên" → sàn, bản cũ đọc thành trần 8 tỷ); đổi ra số vẫn qua `parse_vnd` (luật tiền một nguồn). Hồ sơ chưa có hai ô đó →
        trần = `parse_vnd` cả câu ngân sách như trước. Số dưới 500 nghìn (cụm thiếu đơn vị) bỏ."""
        f = getattr(lead, "fields", {}) or {}

        def doc(v: Any) -> int | None:
            n = self._ngan_sach_vnd(str(v or ""))
            return n if n and n >= 500_000 else None

        tu, den = doc(f.get("ngan_sach_tu")), doc(f.get("ngan_sach_den"))
        if tu is None and den is None:
            return None, doc(getattr(lead, "ngan_sach", None) or f.get("ngan_sach"))
        if tu and den and tu > den:
            tu, den = den, tu
        return tu, den

    def _vec_nhu_cau(self, lead: Any) -> list[float] | None:
        """Vector câu tả nhu cầu của khách. Không có lời tả → KHÔNG gọi Gemini (tiết kiệm quota). Lỗi / hết hạn mức → không vector, vẫn tìm."""
        text = _chu_nhu_cau(lead)
        if not text:
            return None
        nho = self.__dict__.setdefault("_nho_vec_nhu_cau", {})
        if text in nho:
            return nho[text]
        try:
            nhung = self.__dict__.get("_nhung_nhu_cau")
            if nhung is None:
                from .config import load_settings
                from .dia_danh import nhung_gemini
                khoa = [k for k in load_settings().gemini_api_keys if k]
                nhung = nhung_gemini(khoa) if khoa else (lambda _t: None)
                self.__dict__["_nhung_nhu_cau"] = nhung
            v = nhung(text)
        except Exception as e:  # noqa: BLE001
            log.warning("nhúng nhu cầu lỗi (tìm không vector): %s", type(e).__name__)
            return None
        if len(nho) > 256:
            nho.clear()
        nho[text] = v
        return v

    def _can_phu_hop_loc_cung(self, lead: Any, toi_da: int = 3) -> list[dict]:
        """Cách lọc cứng cũ (SRS-5.1zzzzzzz70) — dự phòng khi `tim_nha` lỗi. Tối đa `toi_da` căn khớp loại, thuê / mua, khu vực, ngân sách."""
        if not self.is_configured or lead is None:
            return []
        loc = [f"status=in.({','.join(TRANG_THAI_HIEN)})",
               "deal=eq." + ("cho_thue" if getattr(lead, "loai_giao_dich", "mua") == "thue" else "ban")]
        f = getattr(lead, "fields", {}) or {}
        loai = _LOAI_MUA_SANG_DB.get(str(getattr(lead, "loai_bds", None) or f.get("loai_bds") or "").strip().lower())
        if loai:
            loc.append(f"property_type=eq.{loai}")
        # Ký tự cú pháp của PostgREST (`,` `(` `)` `*` `"`) trong chữ khách làm hỏng bộ lọc `or=(…)` — `cac_khu` bỏ trước khi ghép.
        mau = mau_khu_tron(khu_cua(lead))
        if mau:   # SRS-5.1zzzzzzz553: khớp trọn tên khu ("Quận 1" không ra Quận 10)
            m = _q(mau)
            loc.append(f'or=(district.imatch."{m}",ward.imatch."{m}",street.imatch."{m}")')
        san, ns = self.khoang_gia(lead)   # SRS-5.1zzzzzzz560: bản trước đọc "từ 8 tỷ" thành TRẦN 8 tỷ
        if ns:
            loc.append(f"price_vnd=lte.{int(ns * 1.1)}")
        if san:
            loc.append(f"price_vnd=gte.{int(san * SAN_NOI)}")
        try:
            return danh_dau_lech(self._get(f"listings?{'&'.join(loc)}&select={COT_CAN}&order=updated_at.desc&limit={toi_da}"), lead)
        except Exception as e:  # noqa: BLE001
            log.warning("can_phu_hop lỗi: %s", e)
            return []

    def can_moi_khop(self, lead: Any, ids: list[str], tran: float = 1.15) -> list[dict]:
        """Báo căn mới (SRS-5.1zzzzzzz150): trong `ids` (các tin vừa lên kệ) căn nào khớp CỨNG nhu cầu khách — đúng bán / thuê, loại, KHU VỰC
        (khách đã nêu thì phải trúng), giá ≤ ngân sách × `tran` (vượt nhẹ thì có `_vuot_ngan_sach` = % vượt), xe hơi vào được nếu khách cần.
        Đúng ngân sách xếp trước, rồi tin mới cập nhật trước. Không dùng vector (một lượt gọi DB, không tốn quota)."""
        if not (self.is_configured and lead is not None and ids and co_tieu_chi(lead)):
            return []
        f = getattr(lead, "fields", {}) or {}
        loc = ["status=eq.dang_ban", f"id=in.({','.join(_q(i) for i in ids[:50])})",
               "deal=eq." + ("cho_thue" if getattr(lead, "loai_giao_dich", "mua") == "thue" else "ban")]
        loai = _LOAI_MUA_SANG_DB.get(str(getattr(lead, "loai_bds", None) or f.get("loai_bds") or "").strip().lower())
        if loai:
            loc.append(f"property_type=eq.{loai}")
        mau = mau_khu_tron(khu_cua(lead))
        if mau:   # SRS-5.1zzzzzzz553 (audit 25/11 P1): khớp trọn tên khu — "Quận 1" không ra Quận 10 / 11 / 12
            m = _q(mau)
            loc.append(f'or=(district.imatch."{m}",ward.imatch."{m}",street.imatch."{m}")')
        ns_chu = str(getattr(lead, "ngan_sach", None) or f.get("ngan_sach") or "")
        san, ns = self.khoang_gia(lead)
        if ns:
            loc.append(f"price_vnd=lte.{int(ns * tran)}")
        if san:
            loc.append(f"price_vnd=gte.{int(san * SAN_NOI)}")   # SRS-5.1zzzzzzz286: khách nêu sàn ("từ 8 tỷ") thì không báo căn rẻ hẳn
        if not (ns or san) and ns_chu.strip():
            return []   # khách nêu ngân sách mà không đọc ra số → không đoán
        try:
            rows = self._get(f"listings?{'&'.join(loc)}&select={COT_CAN},car_in_house,updated_at&order=updated_at.desc&limit=30")
        except Exception as e:  # noqa: BLE001
            log.warning("can_moi_khop lỗi: %s", e)
            return []
        if _can_xe_hoi(lead):
            rows = [r for r in rows if str(r.get("access_type")) in ("mat_tien", "hem_xe_tai", "hem_xe_hoi") or r.get("car_in_house")]
        if ns:
            for r in rows:
                g = r.get("price_vnd")
                if isinstance(g, (int, float)) and g > ns:
                    r["_vuot_ngan_sach"] = max(1, round((g / ns - 1) * 100))
        rows.sort(key=lambda r: 1 if r.get("_vuot_ngan_sach") else 0)   # sắp ổn định: giữ thứ tự mới cập nhật trước
        return danh_dau_lech(rows, lead)

    # --- Ghi việc của khách ------------------------------------------------------------------------------------------
    def ghi_quan_tam(self, buyer_id: str, ma: list[str]) -> bool:
        try:
            self._request("POST", "rpc/mark_listing_interest", data={"p_codes": ma, "p_buyer_id": buyer_id})
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("ghi_quan_tam lỗi: %s", e)
            return False

    def ghi_khong_hop(self, buyer_id: str, can: list[dict], ly_do: str = "", user_key: str | None = None) -> bool:
        """Khách chê căn (SRS-5.1zzzzzzz175): `interests` (khách, căn) → `trang_thai = khong_hop` + `ly_do` nguyên văn khách nói (có thể rỗng).
        Dòng "quan tâm" cũ của cùng căn bị đè — khách đổi ý quan tâm lại thì `mark_listing_interest` đè ngược về `quan_tam`."""
        dong = [{"buyer_id": buyer_id, "listing_id": c["id"], "trang_thai": "khong_hop", "ly_do": (ly_do or "")[:300] or None}
                for c in can if c.get("id")]
        if not dong:
            return False
        try:
            self._request("POST", "interests?on_conflict=buyer_id,listing_id", data=dong, prefer="resolution=merge-duplicates,return=minimal")
        except Exception as e:  # noqa: BLE001
            log.warning("ghi_khong_hop lỗi: %s", e)
            return False
        if user_key:
            self.__dict__.setdefault("_nho_khong_hop", {}).pop(user_key, None)
        return True

    def ngung_bao_can(self, buyer_id: str, tat: bool) -> bool:
        """Khách bảo đừng báo căn mới nữa (hoặc xin báo lại) — `buyers.bao_can_moi` (SRS-5.1zzzzzzz175); `bao_can_moi.chay_mot_luot` đọc cờ này."""
        try:
            self._patch(f"buyers?id=eq.{buyer_id}", {"bao_can_moi": not tat})
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("ngung_bao_can lỗi: %s", e)
            return False

    def _lich_xem(self, buyer_id: str) -> list[dict]:
        """Lịch xem CÒN HIỆU LỰC của khách (chờ xác nhận / đã chốt), mới trước; lịch chốt mà buổi xem qua rồi (không
        ghi được giờ xem: quá 30 ngày) thì không tính."""
        hien = datetime.now(timezone.utc)
        iso = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")   # noqa: E731
        return self._get(f"viewings?buyer_id=eq.{buyer_id}&status=in.(proposed,pending,confirmed)"
                         f"&or=(status.neq.confirmed,slot.gte.%22{iso(hien)}%22,and(slot.is.null,created_at.gte.%22{iso(hien - timedelta(days=30))}%22))"
                         "&select=id,listing_id,listing_code,time_text,status&order=created_at.desc&limit=10") or []

    def ghi_hen_xem(self, buyer_id: str, can: dict, gio: str) -> str:
        """MỘT lịch còn hiệu lực cho mỗi (khách, căn) — trả "moi" / "doi" / "giu", "" = lỗi. `gio` là giờ ĐẦY ĐỦ AI đọc ra sau khi khách đổi / nói
        thêm ("chiều" rồi "4h" → "4h chiều", SRS-157) nên ghi ĐÈ, không nối chuỗi (SRS-5.1zzzzzzz560: "15h" đổi "5h" từng giữ "15h"). Lịch đã chốt
        mà đổi giờ → chính dòng đó về `proposed`, chờ xác nhận lại. Trigger DB báo admin khi tạo / đổi giờ."""
        gio = gio.strip()[:200]
        try:
            co = next((v for v in self._lich_xem(buyer_id) if v.get("listing_id") == can["id"]), None)
            if co:
                if _cung_gio(co.get("time_text"), gio):
                    return "giu"
                self._patch(f"viewings?id=eq.{co['id']}",
                            {"time_text": gio, **({"status": "proposed", "slot": None} if co.get("status") == "confirmed" else {})})
                return "doi"
            self._post("viewings", {"listing_id": can["id"], "listing_code": can.get("code"), "buyer_id": buyer_id,
                                    "time_text": gio, "status": "proposed", "source": "bot_python"}, prefer="return=minimal")
            return "moi"
        except Exception as e:  # noqa: BLE001
            log.warning("ghi_hen_xem lỗi: %s", e)
            return ""

    def huy_hen_xem(self, buyer_id: str, ma: list[str]) -> tuple[list[dict], list[dict]]:
        """Khách huỷ lịch xem căn `ma` (SRS-5.1zzzzzzz560) → (lịch vừa huỷ, lịch còn hiệu lực trước khi huỷ). Mã không khớp mà khách chỉ có một lịch
        thì là lịch đó; nhiều lịch thì không đoán. Trigger DB báo admin. Lỗi kho thì ném."""
        lich = self._lich_xem(buyer_id)
        ma = {str(m).strip().lstrip("#").upper() for m in ma}
        huy = [v for v in lich if str(v.get("listing_code") or "").upper() in ma] or (lich if len(lich) == 1 else [])
        if huy:
            self._patch(f"viewings?id=in.({','.join(v['id'] for v in huy)})", {"status": "cancelled"})
        return huy, lich

    def lich_xem_cua(self, user_key: str) -> list[dict]:
        """Lịch xem còn hiệu lực theo Zalo của khách — cho lượt ĐỌC Ý biết giờ đang ghi để ghi giờ đầy đủ khi khách đổi / huỷ. Lỗi → []."""
        try:
            bid = self._id_khach(user_key) if self.is_configured and user_key else None
            return self._lich_xem(bid) if bid else []
        except Exception as e:  # noqa: BLE001
            log.warning("lich_xem_cua lỗi: %s", e)
            return []

    def lich_dang_cho(self, buyer_id: str) -> list[dict]:
        """Lịch hẹn xem khách này đang chờ xác nhận (mã căn + chữ giờ đã ghi) — cho lời đáp biết lịch đã có gì, khỏi hỏi lại / tự thêm ngày."""
        try:
            return [r for r in self._lich_xem(buyer_id) if r.get("status") != "confirmed" and r.get("time_text")][:3]
        except Exception as e:  # noqa: BLE001
            log.warning("lich_dang_cho lỗi: %s", e)
            return []

    def ghi_sdt_hen_xem(self, buyer_id: str, sdt: str) -> bool:
        """Khách để số điện thoại: ưu tiên ghi vào lịch đang chờ mới nhất CHƯA có số (kèm xem căn),
        nếu không có lịch chờ thì lưu số vào hồ sơ khách và xếp tin báo admin tư vấn (bảo toàn lead, SRS-5.1zzzzzzz388)."""
        try:
            co = self._get(f"viewings?buyer_id=eq.{buyer_id}&status=in.(proposed,pending)&phone=is.null"
                           "&order=created_at.desc&limit=1&select=id,listing_id,listing_code")
            if co:
                lich = co[0]
                self._request("PATCH", f"viewings?id=eq.{lich['id']}", data={"phone": sdt}, prefer="return=minimal")
                self._xep_tin_admin({"buyer_id": buyer_id, "listing_id": lich.get("listing_id"), "viewing_id": lich["id"],   # SRS-5.1zzzzzzz321
                                     "due_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                     "note": f"Khách lịch xem #{lich.get('listing_code') or '?'} để lại SĐT {sdt}, gọi xác nhận giúp em nha"})
                return True
            # Không có lịch chờ: cập nhật SĐT vào hồ sơ khách và xếp tin báo admin tư vấn (SRS-5.1zzzzzzz388)
            self._request("PATCH", f"buyers?id=eq.{buyer_id}", data={"phone": sdt}, prefer="return=minimal")
            self._xep_tin_admin({"buyer_id": buyer_id,
                                 "due_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                 "note": f"Khách để lại SĐT {sdt} khi đang chat, gọi tư vấn hỗ trợ giúp em nha"})
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("ghi_sdt_hen_xem lỗi: %s", e)
            return False

    def ghi_hoi_chu_nha(self, buyer_id: str, can: dict, cau_hoi: str) -> bool:
        """Câu khách hỏi → `info_requests` (DB tự giao chủ nhà / admin). Cùng câu đang chờ thì không tạo thêm. SRS-5.1zzzzzzz552: câu đã che
        SĐT / link / số nhà (`che_loi_chuyen`); khách đã gửi `TRAN_CAU_HOI_NGAY` câu trong 24 giờ thì không ghi thêm."""
        cau_hoi = che_loi_chuyen(cau_hoi.strip())[:500]
        try:
            co = self._get(f"info_requests?buyer_id=eq.{buyer_id}&listing_id=eq.{can['id']}&status=eq.pending"
                           f"&question=eq.{_q(cau_hoi)}&select=id")
            if co:
                return True
            tu = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 86400))
            dem = self._get(f"info_requests?buyer_id=eq.{buyer_id}&source=eq.buyer_ask&created_at=gte.{_q(tu)}&select=id"
                            f"&limit={TRAN_CAU_HOI_NGAY}")
            if len(dem or []) >= TRAN_CAU_HOI_NGAY:
                log.warning("ghi_hoi_chu_nha: khách đã gửi %d câu trong 24 giờ — không ghi thêm", len(dem))
                return False
            self._post("info_requests", {"listing_id": can["id"], "buyer_id": buyer_id, "question": cau_hoi,
                                         "status": "pending", "source": "buyer_ask"}, prefer="return=minimal")
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("ghi_hoi_chu_nha lỗi: %s", e)
            return False

    def xin_them_anh(self, buyer_id: str, can: dict) -> bool:
        """Khách mua xin ảnh mà căn chưa có / đã gửi đủ → nhờ chủ nhà gửi thêm (SRS-5.1zzzzzzz254)."""
        return self.ghi_hoi_chu_nha(buyer_id, can, XIN_THEM_ANH)

    def can_cho_anh(self, user_key: str) -> list[str]:
        """Mã tin (8 ký tự) các căn của chủ nhà `user_key` đang có câu khách mua "xin thêm ảnh" chờ trả lời, câu MỚI nhất trước — tin hệ thống
        vừa nhắn chủ nhà (SRS-5.1zzzzzzz258). Lỗi / không có → []."""
        if not (self.is_configured and user_key):
            return []
        try:
            s = self._get(f"sellers?zalo_user_id=eq.{_q(user_key)}&select=id")
            tin = self._get(f"listings?seller_id=eq.{s[0]['id']}&select=id,code") if s else []
            if not tin:
                return []
            ma = {t["id"]: str(t.get("code") or "").upper() for t in tin}
            rows = self._get(f"info_requests?listing_id=in.({','.join(ma)})&status=eq.pending&question=eq.{_q(XIN_THEM_ANH)}"
                             "&select=listing_id&order=created_at.desc")
        except Exception as e:  # noqa: BLE001
            log.warning("can_cho_anh lỗi: %s", e)
            return []
        return list(dict.fromkeys(ma[r["listing_id"]] for r in rows if ma.get(r.get("listing_id"))))

    def tra_loi_xin_anh(self, user_key: str, code: str, so_anh: int) -> int:
        """Chủ nhà (Zalo `user_key`) vừa gửi `so_anh` ảnh vào căn `code` → mọi câu "xin thêm ảnh" đang chờ của căn đó thành đã trả lời (trigger
        báo lại khách). Trả số câu đã đặt; lỗi / không có → 0."""
        if not (self.is_configured and user_key and code and so_anh > 0):
            return 0
        try:
            s = self._get(f"sellers?zalo_user_id=eq.{_q(user_key)}&select=id")
            tin = self._get(f"listings?seller_id=eq.{s[0]['id']}&code=eq.{_q(code)}&select=id") if s else []
            if not tin:
                return 0
            rows = self._get(f"info_requests?listing_id=eq.{tin[0]['id']}&status=eq.pending&question=eq.{_q(XIN_THEM_ANH)}&select=id")
        except Exception as e:  # noqa: BLE001
            log.warning("tra_loi_xin_anh lỗi: %s", e)
            return 0
        return sum(1 for r in rows if self.tra_loi_cau_hoi(r["id"], f"chủ nhà đã gửi thêm {so_anh} ảnh"))

    # --- Trả lời câu khách hỏi ----------------------------------------------------------------------------------------
    def cau_hoi_cho_nguoi_ban(self, user_key: str) -> list[dict]:
        """Câu khách hỏi đang chờ về căn của CHÍNH người rao này (kể cả câu quá hạn đã chuyển admin — chủ đáp muộn vẫn tới khách, SRS-560), mới trước. Nhớ 60 giây mỗi người — lượt chat nào của
        người rao cũng gọi; trả lời xong thì xoá nhớ (`tra_loi_cau_hoi`)."""
        if not (self.is_configured and user_key):
            return []
        nho = self.__dict__.setdefault("_cau_hoi_nho", {})
        if user_key in nho and time.time() - nho[user_key][0] < 60:
            return nho[user_key][1]
        ra = self._cau_hoi_cho(user_key)
        nho[user_key] = (time.time(), ra)
        return ra

    def _cau_hoi_cho(self, user_key: str) -> list[dict]:
        try:
            s = self._get(f"sellers?zalo_user_id=eq.{_q(user_key)}&select=id")
            if not s:
                return []
            tin = self._get(f"listings?seller_id=eq.{s[0]['id']}&select=id,code")
            if not tin:
                return []
            ma = {t["id"]: t.get("code") for t in tin}
            ds = ",".join(ma)
            rows = self._get(f"info_requests?listing_id=in.({ds})&status=eq.pending&source=eq.buyer_ask"
                             "&or=(assignee.eq.seller,chu_nha_qua_han_at.not.is.null)"
                             f"&question=not.in.(xac_nhan_lich,con_ban)&select=id,listing_id,question&order=created_at.desc&limit=5")
            return [{**r, "code": ma.get(r["listing_id"])} for r in {(r["listing_id"], r["question"]): r for r in rows}.values()]   # nhiều khách hỏi cùng câu → một dòng
        except Exception as e:  # noqa: BLE001
            log.warning("cau_hoi_cho_nguoi_ban lỗi: %s", e)
            return []

    def tra_loi_cau_hoi(self, ir_id: str, tra_loi: str) -> bool:
        """Đặt câu trả lời → trigger `info_request_bao_lai_khach` nhắn lại khách. SRS-5.1zzzzzzz552: lời đã che SĐT / link / số nhà của căn
        (`che_loi_chuyen`) — chủ nhà hay admin gõ gì thì khách cũng không nhận số / link để giao dịch ngoài. Khách khác đang chờ CÙNG câu ở cùng căn
        cũng nhận lời này (SRS-5.1zzzzzzz560), trừ câu xác nhận lịch (mỗi khách một giờ)."""
        self.__dict__.setdefault("_cau_hoi_nho", {}).clear()
        loc = f"id=eq.{_q(ir_id)}"
        try:
            dc = self._get(f"info_requests?id=eq.{_q(ir_id)}&select=listing_id,question,listings(location_raw)") or [{}]
            so_nha = ((dc[0] or {}).get("listings") or {}).get("location_raw")
            if dc[0].get("listing_id") and dc[0].get("question") not in (None, "", "xac_nhan_lich"):
                loc = f"listing_id=eq.{dc[0]['listing_id']}&question=eq.{_q(dc[0]['question'])}&source=eq.buyer_ask"
        except Exception as e:  # noqa: BLE001 — không đọc được địa chỉ thì vẫn che SĐT / link / số nhà có chữ dẫn
            log.warning("tra_loi_cau_hoi: đọc địa chỉ căn lỗi (%s)", type(e).__name__)
            so_nha = None
        try:
            from datetime import datetime, timezone
            self._patch(f"info_requests?{loc}&status=eq.pending",
                        {"status": "answered", "answer": che_loi_chuyen(tra_loi.strip(), so_nha)[:1000],
                         "answered_at": datetime.now(timezone.utc).isoformat()})
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("tra_loi_cau_hoi lỗi: %s", e)
            return False

    def la_nhan_vien(self, user_key: str) -> bool:
        """Admin (theo Zalo ID) — chỉ admin dùng lệnh "#mã: câu trả lời" (CTV bỏ 28/10/2026, SRS-5.1zzzzzzz238)."""
        if not (self.is_configured and user_key):
            return False
        try:
            u = _q(user_key)
            return bool(self._get(f"admins?zalo_user_id=eq.{u}&select=zalo_user_id"))
        except Exception as e:  # noqa: BLE001
            log.warning("la_nhan_vien lỗi: %s", e)
            return False

    def cau_cho_theo_ma(self, ma: str) -> list[dict] | None:
        """Câu khách mua đang chờ trả lời của tin `ma` (lệnh admin "#mã: …"), cũ trước: id, ma_ngan (4 ký tự đầu id = mã câu), question,
        ten_khach, viewing_id / gio (câu xác nhận lịch). None = không thấy tin; lỗi kho thì ném ra cho engine báo admin. SRS-5.1zzzzzzz552
        (audit 25/11 P0): bản cũ trả lời câu MỚI NHẤT của căn bất kể khách nào / loại nào — admin trả lời lịch của khách A thì khách B nhận."""
        can = self.can_theo_ma([ma]) or self._get(f"listings?code=eq.{_q(ma)}&select=id,code")
        if not can:
            return None
        lid = can[0]["id"]
        rows = self._get(f"info_requests?listing_id=eq.{lid}&status=eq.pending&source=eq.buyer_ask&buyer_id=not.is.null"
                         "&select=id,question,buyer_id,buyers(name)&order=created_at.asc&limit=20") or []
        lich = (self._get(f"viewings?listing_id=eq.{lid}&status=in.(proposed,pending,confirmed)&select=id,buyer_id,time_text"
                          "&order=created_at.desc") or []) if any(r.get("question") == "xac_nhan_lich" for r in rows) else []
        vw: dict[str, dict] = {}
        for v in lich:
            vw.setdefault(v.get("buyer_id"), v)   # lịch mới nhất của từng khách ở căn này
        ra = []
        for r in rows:
            v = (vw.get(r.get("buyer_id")) or {}) if r.get("question") == "xac_nhan_lich" else {}
            ra.append({"id": r["id"], "ma_ngan": str(r["id"]).replace("-", "")[:4].upper(), "question": r.get("question") or "",
                       "ten_khach": ((r.get("buyers") or {}).get("name") or "").strip(), "viewing_id": v.get("id"),
                       "gio": (v.get("time_text") or "").strip()})
        return ra

    def chot_lich(self, viewing_id: str, slot: str | None = None) -> bool:
        """Admin đồng ý đúng giờ khách hẹn (AI đọc, `Engine._doc_y_chot_lich`) → lịch `confirmed`. SRS-5.1zzzzzzz552: trigger DB không tự chốt
        nữa (bản cũ chốt mọi câu admin trả lời, kể cả "chủ bận thứ 7"). SRS-5.1zzzzzzz553: kèm `slot` (giờ xem AI đọc ra, ISO) thì trigger
        `viewings_hen_hoi_cam_nhan` hẹn hỏi cảm nhận 4 giờ sau buổi xem."""
        try:
            self._patch(f"viewings?id=eq.{_q(viewing_id)}&status=in.(proposed,pending)", {"status": "confirmed", **({"slot": slot} if slot else {})})
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("chot_lich lỗi: %s", e)
            return False

    # --- Chốt kèo ------------------------------------------------------------------------------------------------
    def ghi_deal(self, listing_id: str, ti_le_phi: float | None, gia_chot: str | None = None) -> bool:
        """Tin vừa chuyển `da_chot` → một dòng `deals`. Chỉ gọi lúc ĐỔI trạng thái sang `da_chot` (`ma_trang_thai` trả None khi không đổi), nên
        một lần chốt một dòng. SRS-5.1zzzzzzz285: bỏ khoá duy nhất (listing_id, buyer_id) nulls not distinct — căn cho thuê chốt lại năm sau
        (khách ngoài hệ thống, buyer_id rỗng) trước đây không ghi được giao dịch thứ hai. `price_vnd` = giá RAO lúc chốt; SRS-5.1zzzzzzz456: chủ
        đã báo giá chốt (ô riêng `gia_chot`, hỏi từ lúc đã cọc) thì ghi luôn `gia_chot_vnd` (đổi bằng `parse_vnd` — luật tiền một nguồn)."""
        # SRS-5.1zzzzzzz542 (audit ECC P1-9): bản trước nuốt mọi lỗi (`log.warning`), mà hàm chỉ được gọi ĐÚNG lượt đổi sang `da_chot` — lượt
        # lưu sau trạng thái không đổi nên không gọi lại: một lần Supabase chớp là mất dòng `deals` (căn cứ phí) vĩnh viễn, không ai biết.
        # Nay: hụt thì giữ ở `_deal_cho_ghi` (giữ nguyên giờ chốt), mỗi lượt lưu sau thử lại (`ghi_deal_con_treo`), lần hụt đầu ghi sổ lỗi.
        # Lần thử lại kiểm trước dòng cùng giờ chốt đã có chưa — POST tới nơi mà mất câu trả lời thì không ghi đúp.
        from datetime import datetime, timezone
        cho = self.__dict__.setdefault("_deal_cho_ghi", {})
        treo = cho.get(listing_id)
        closed_at = treo["closed_at"] if treo else datetime.now(timezone.utc).isoformat()
        try:
            if treo and self._get(f"deals?listing_id=eq.{listing_id}&closed_at=eq.{urllib.parse.quote(closed_at)}&select=id&limit=1"):
                cho.pop(listing_id, None)
                return True
            tin = self._get(f"listings?id=eq.{listing_id}&select=price_vnd")
            dong: dict[str, Any] = {"listing_id": listing_id, "closed_at": closed_at}
            if tin and tin[0].get("price_vnd"):
                dong["price_vnd"] = tin[0]["price_vnd"]
            if ti_le_phi is not None:
                dong["fee_pct"] = round(ti_le_phi * 100, 3)
            chot = self._ngan_sach_vnd(gia_chot or "")
            if chot:
                dong["gia_chot_vnd"] = chot
            self._request("POST", "deals", data=dong, prefer="return=minimal")
            if chot:
                self.__dict__.setdefault("_gia_chot_da_ghi", {})[listing_id] = chot
            cho.pop(listing_id, None)
            return True
        except Exception as e:  # noqa: BLE001 — lỗi không chặn lượt lưu; giữ lại để thử lại
            cho[listing_id] = {"ti_le_phi": ti_le_phi, "gia_chot": gia_chot, "closed_at": closed_at}
            log.warning("ghi_deal lỗi (%s) — giữ để thử lại lượt lưu sau", type(e).__name__)
            ghi = getattr(self, "_ghi_so_loi", None)
            if treo is None and ghi is not None:
                ghi("ghi deal", f"tin {listing_id}: ghi dòng deals hụt ({type(e).__name__}) — giữ để thử lại lượt lưu sau")
            return False

    def ghi_deal_con_treo(self) -> None:
        """Thử lại các dòng `deals` lần trước ghi hụt (SRS-5.1zzzzzzz542). Gọi đầu mỗi lượt lưu; thường rỗng, không tốn truy vấn nào."""
        for lid, v in list(self.__dict__.get("_deal_cho_ghi", {}).items()):
            self.ghi_deal(lid, v["ti_le_phi"], v["gia_chot"])

    def cap_nhat_gia_chot(self, listing_id: str, gia_chot: str) -> None:
        """SRS-5.1zzzzzzz456: chủ báo giá chốt SAU lượt đổi sang `da_chot` (bot hỏi ở lượt kế) → điền `gia_chot_vnd` cho dòng `deals` mới nhất
        của căn. Nhớ theo căn để mỗi lượt lưu không gọi lại khi giá không đổi."""
        chot = self._ngan_sach_vnd(gia_chot)
        nho = self.__dict__.setdefault("_gia_chot_da_ghi", {})
        if not chot or nho.get(listing_id) == chot:
            return
        try:
            dong = self._get(f"deals?listing_id=eq.{listing_id}&select=id,gia_chot_vnd&order=closed_at.desc&limit=1")
            if dong and dong[0].get("gia_chot_vnd") != chot:
                self._request("PATCH", f"deals?id=eq.{dong[0]['id']}", data={"gia_chot_vnd": chot}, prefer="return=minimal")
            nho[listing_id] = chot
        except Exception as e:  # noqa: BLE001
            log.warning("cap_nhat_gia_chot lỗi: %s", e)


# --- Khối đưa cho model ---------------------------------------------------------------------------------------------
_TEN_LOAI = {"nha_pho": "nhà phố", "nha_cap4": "nhà cấp 4", "biet_thu": "biệt thự", "chung_cu": "căn hộ", "dat": "đất",
             "phong_tro": "phòng trọ", "mat_bang": "mặt bằng", "toa_nha": "toà nhà / CHDV", "kho_xuong": "kho xưởng",
             "dat_nong_nghiep": "đất nông nghiệp", "dat_kinh_doanh": "đất kinh doanh"}


def danh_dau_lech(can: list[dict], lead: Any) -> list[dict]:
    """Ghi lên từng căn điểm LỆCH so với nhu cầu mềm của khách — phòng ngủ, diện tích (SRS-5.1zzzzzzz177; chat thử 24/10: khách cần 2PN, bot
    đưa căn 1PN mà chỉ nói "khác khu"). `tim_nha` chỉ cộng điểm cho hai tiêu chí này nên căn lệch vẫn lọt; lời bot phải nói thẳng."""
    f = getattr(lead, "fields", {}) or {}
    pn = int(_so_dau(getattr(lead, "so_phong_ngu", None) or f.get("so_phong_ngu")) or 0)
    dt = khoang_dien_tich(lead)[0]
    for c in can:
        b = c.get("bedrooms")
        if pn:
            if not isinstance(b, (int, float)):
                c["_thieu_pn"] = (None, pn)
            elif b < pn:
                c["_thieu_pn"] = (int(b), pn)
        tang = _so_tang(lead)   # SRS-5.1zzzzzzz262: cùng cách phòng ngủ — căn ít tầng hơn / chưa rõ số tầng thì nói thẳng
        if tang:
            t = c.get("floors")
            if not isinstance(t, (int, float)):
                c["_thieu_tang"] = (None, tang)
            elif t < tang:
                c["_thieu_tang"] = (int(t), tang)
        a = c.get("area_m2")
        if dt and isinstance(a, (int, float)) and a < dt:
            c["_nho_dt"] = (float(a), float(dt))
        # SRS-5.1zzzzzzz179 mục 2: khách muốn gần tiện ích mà căn chưa có dữ liệu (toạ độ chỉ cấp phường / Overpass chưa chạy) hoặc loại đó
        # không có trong 1 km → ghi rõ để bot nói "chưa rõ", không nói "gần trường" khi dữ liệu không có (lỗi MOSO AI mắc 25/10).
        muon = loai_tien_ich(lead)
        if muon:
            gan = c.get("tien_ich_gan")
            co = {t.get("loai") for t in gan if isinstance(t, dict) and _so_dau(t.get("m")) is not None and _so_dau(t.get("m")) <= 1000} \
                if isinstance(gan, list) else set()
            thieu = [TIEN_ICH_LOAI[m] for m in muon if m not in co]
            if thieu:
                c["_chua_ro_tien_ich"] = thieu
    return can


def gia_moi_m2(c: dict) -> str | None:
    """"≈ 83,3 triệu/m²" từ `price_vnd` / `area_m2` (SRS-5.1zzzzzzz179 mục 4; MOSO hiện giá/m² trên mỗi thẻ). Thiếu một trong hai → None.
    Tin thuê (deal cho_thue) không tính — giá tháng chia m² không có nghĩa với khách."""
    gia, dt = c.get("price_vnd"), c.get("area_m2")
    if c.get("deal") == "cho_thue" or not isinstance(gia, (int, float)) or not isinstance(dt, (int, float)) or gia <= 0 or dt <= 0:
        return None
    trieu = gia / dt / 1_000_000
    chu = f"{trieu:,.1f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"≈ {chu} triệu/m²"


def phap_ly_can(c: dict) -> str:
    """Pháp lý một căn cho bot phía mua (SRS-5.1zzzzzzz438): nhãn loại giấy (`LOAI_PHAP_LY`), hoàn công, rồi các ô pháp lý công khai chủ đã nói
    (thời hạn đất thuê, thế chấp, quy hoạch…). Bản trước chỉ có nhãn — khách hỏi "đất thuê tới năm nào" thì bot không có dữ kiện dù DB có."""
    phan = [nhan_phap_ly(c.get("legal_status")) or ""]
    if c.get("has_completion") is not None:
        phan.append("đã hoàn công" if c["has_completion"] else "chưa hoàn công")
    phan += [f"{nhan_o_ngan(k)}: {c[k]}" for k in O_PHAP_LY_CONG_KHAI if isinstance(c.get(k), str) and c[k].strip()]
    return "; ".join(p for p in phan if p)


def dong_can(c: dict) -> str:
    """Một căn thành một dòng cho model: mã, loại, đường / phường / quận (không số nhà), diện tích, giá, phòng ngủ, kết cấu."""
    vi_tri = ", ".join(str(c[k]) for k in ("street", "ward", "district") if c.get(k))
    phan = [f"#{c.get('code')}", _TEN_LOAI.get(str(c.get("property_type")), "BĐS"), vi_tri]
    if c.get("area_m2"):
        phan.append(f"{c['area_m2']:g} m²" if isinstance(c["area_m2"], (int, float)) else f"{c['area_m2']} m²")
    if c.get("price_raw"):
        phan.append(f"giá {c['price_raw']}")
    gm2 = gia_moi_m2(c)
    if gm2:
        phan.append(gm2)
    if c.get("chinh_chu") is True:
        phan.append("chính chủ rao")
    if c.get("can_kiem_chung"):   # SRS-5.1zzzzzzz466: người rao hạng Đồng, căn thứ 6 trở đi — vẫn giới thiệu, nói rõ
        phan.append("THÔNG TIN CẦN KIỂM CHỨNG THÊM (nói rõ với khách khi giới thiệu căn này)")
    if c.get("bedrooms"):
        phan.append(f"{c['bedrooms']} phòng ngủ")
    if c.get("floors_text"):
        phan.append(str(c["floors_text"]))
    pl = phap_ly_can(c)
    if pl:
        phan.append(f"pháp lý {pl}")
    if c.get("direction"):
        phan.append(f"hướng {c['direction']}")
    # SRS-5.1zzzzzzz335: đường vào (mặt tiền / hẻm) và tiện ích CÓ THẬT quanh căn — model suy luận từ đây ("trong hẻm nên thường yên tĩnh"),
    # nói "gần <tên>" chỉ khi dòng này có (khách ảo 02/11: bot bịa "gần trường Hồng Hà" khi dòng căn không ghi tiện ích nào).
    duong_vao = {"mat_tien": "mặt tiền đường", "hem_xe_hoi": "trong hẻm xe hơi", "hem_xe_tai": "trong hẻm xe tải",
                 "hem_xe_may": "trong hẻm xe máy", "hem": "trong hẻm"}.get(str(c.get("access_type") or ""))
    if duong_vao:
        rong = _so_dau(c.get("alley_width_m")) if duong_vao.startswith("trong hẻm") else None
        phan.append(duong_vao + (f" (hẻm rộng {rong:g} m)" if rong else ""))
    gan = c.get("tien_ich_gan")
    if isinstance(gan, list):
        met = lambda t: float(t["m"]) if isinstance(t.get("m"), (int, float)) else _so_dau(t.get("m"))   # 0 m (sát bên) vẫn là số
        ti = sorted((t for t in gan if isinstance(t, dict) and t.get("ten") and met(t) is not None and met(t) <= 1000), key=met)[:3]
        phan += [f"gần {t['ten']} ~{met(t):g} m" for t in ti]
    if c.get("status") == "da_coc":
        phan.append("(đã có khách cọc)")
    if c.get("_ke_thua"):   # SRS-5.1zzzzzzz283: phần chung của dự án / mẫu nhà mà căn kế thừa
        phan.append(str(c["_ke_thua"]))
    if c.get("_ly_do"):
        phan.append(f"vì sao hợp: {c['_ly_do']}")
    if c.get("_vuot_ngan_sach"):
        phan.append(f"VƯỢT ngân sách khách nêu khoảng {c['_vuot_ngan_sach']}%")
    if c.get("_thieu_pn"):
        co, can_ = c["_thieu_pn"]
        phan.append(f"CHƯA RÕ số phòng ngủ (khách cần {can_})" if co is None else f"ÍT phòng ngủ hơn khách cần (có {co}, khách cần {can_})")
    if c.get("_thieu_tang"):
        co, can_ = c["_thieu_tang"]
        phan.append(f"CHƯA RÕ số tầng (khách muốn {can_} tầng)" if co is None else f"ÍT tầng hơn khách muốn (có {co} tầng, khách muốn {can_})")
    if c.get("_nho_dt"):
        phan.append(f"NHỎ hơn diện tích khách muốn ({c['_nho_dt'][0]:g} m², khách muốn {c['_nho_dt'][1]:g} m²)")
    if c.get("_chua_ro_tien_ich"):
        phan.append("CHƯA RÕ có gần " + " / ".join(c["_chua_ro_tien_ich"]) + " không (hệ thống chưa có dữ liệu tiện ích quanh căn này)")
    so_anh = c.get("_so_anh")
    if isinstance(so_anh, int):
        phan.append(f"ảnh: có {so_anh} ảnh, tự gửi kèm khi dán link; khách xin ảnh thì làm theo phần EM VỪA GHI LƯỢT NÀY" if so_anh else "ảnh: CHƯA có ảnh nào trên hệ thống")
    if c.get("code"):
        phan.append(f"link {SITE_URL}/nha-dat/{c['code']}")
    return " · ".join(p for p in phan if p)


# Khách nêu SÀN ngân sách: căn dưới sàn quá 20 % không đưa (cùng biên nới 20 % của trần) — SRS-5.1zzzzzzz286.
SAN_NOI = 0.8


def co_tieu_chi(lead: Any) -> bool:
    """Đủ tiêu chí để gợi ý căn: khách đã nêu CẢ KHU VỰC VÀ NGÂN SÁCH (SRS-5.1zzzzzzz214, chủ dự án 27/10 "ừ" — khách ảo 26/10: Thư thuê
    7–9 triệu mới nói khu vực đã bị đưa căn 17 triệu; bản cũ "hoặc"). Loại BĐS một mình chưa đủ — "nhà phố" thì căn nào cũng khớp."""
    f = getattr(lead, "fields", {}) or {}
    return all(str(getattr(lead, k, None) or f.get(k) or "").strip() for k in ("khu_vuc", "ngan_sach"))


def khoi_can_cho_khach(can: list[dict], chua_co_tieu_chi: bool = False, ngan_sach_chua_ro: bool = False) -> str:
    """Khối căn đưa cho model phía mua. SRS-5.1zzzzzzz145 (chủ dự án 23/10: "sợ sếp chửi", "sếp thích trả lời như người"): bản trước dạy model
    "luôn kèm mã #" và đặt tên khối "RỔ" — model đọc mã tin, nói "trong rổ", liệt kê bằng dấu "·"; và viết "em" giữa lời xưng "cháu".
    SRS-5.1zzzzzzz146 (cùng ngày: "gửi luôn căn gợi ý rồi sau mới hỏi thêm"): thứ tự tin là căn → MỘT câu hỏi ngắn (giọng theo `GIONG`)."""
    if not can and ngan_sach_chua_ro:   # SRS-5.1zzzzzzz553: ngân sách thiếu đơn vị — chưa tìm căn (`KhoNguoiMua.ngan_sach_chua_ro`)
        return ("\nCĂN ĐANG RAO: ngân sách khách nêu chưa rõ đơn vị (tỷ hay triệu) nên chưa tìm căn. Lượt này CHƯA giới thiệu căn nào và KHÔNG "
                "nói \"chưa có căn\"; hỏi lại thật ngắn tầm ngân sách bao nhiêu tỷ (mua) hay bao nhiêu triệu một tháng (thuê) (xưng hô y như các "
                "lượt trước).\n")
    if not can and chua_co_tieu_chi:
        return ("\nCĂN ĐANG RAO: khách chưa nêu đủ khu vực và ngân sách nên chưa tìm căn. Lượt này CHƯA giới thiệu căn nào và KHÔNG nói \"chưa có "
                "căn\"; chỉ hỏi đúng câu thông tin ở trên, thật ngắn (xưng hô y như các lượt trước).\n")
    if not can:
        # AU-04 (Đợt 4, SRS-5.1zzzzzzz328): lời hứa báo lại thành DỮ KIỆN — vòng `bao_can_moi` thật sự nhắn khách khi có căn mới khớp (8–21 giờ,
        # `buyers.bao_can_moi` mặc định bật), nên được nói; bản trước "nói sẽ báo" đụng "không hứa sẽ báo lại" của `khoi_viec_vua_ghi([])`.
        return ("\nCĂN ĐANG RAO: chưa có căn nào khớp nhu cầu khách. KHÔNG giới thiệu căn nào, KHÔNG bịa căn. DỮ KIỆN: hệ thống tự nhắn khách khi "
                "có căn mới khớp nhu cầu (chỉ gửi trong khung 8–21 giờ hằng ngày) — được nói có căn phù hợp em nhắn liền, trừ khi khách đã bảo đừng báo "
                "(xưng hô y như các lượt trước).\n")
    # SRS-5.1zzzzzzz212 (bắn thử 5 khách, anh M.: "căn nào đang có HĐ thuê thì gửi" → bot "em sẽ hỏi chủ nhà rồi báo lại" mà không có việc nào
    # được ghi): lời hứa chỉ khi đã ghi việc thật. SRS-5.1zzzzzzz335 (ca thật 02/11 "nhà Q8 dưới 7 tỉ yên tĩnh": rổ 3 căn hợp mà bot đưa 1 căn
    # theo khuôn BỐN ĐOẠN — "Căn nằm đúng khu vực anh chọn.", "Tin chưa ghi thông tin về độ yên tĩnh."; chủ dự án: "chat chán quá"): bỏ khuôn
    # đếm đoạn và "kể ĐÚNG vì sao hợp"; đưa 2–3 căn một lượt, mở bằng tầm giá; được SUY LUẬN có chữ "thường" từ thông số có thật trong dòng căn.
    return ("\nCĂN ĐANG RAO (chỉ được giới thiệu các căn dưới đây; không đọc số nhà; điều dòng căn KHÔNG ghi thì không khẳng định — nói gọn là tin "
            "chưa ghi. CHỈ nói đã chuyển câu hỏi cho chủ nhà khi phần \"EM VỪA GHI LƯỢT NÀY\" có việc chuyển câu đó; không có thì KHÔNG hứa hỏi "
            "chủ hay báo lại). CÁCH NÓI — ấm, như người môi giới nhắn Zalo cho khách, không như bảng liệt kê:\n"
            "  • Có từ 2 căn trở lên thì giới thiệu 2–3 căn hợp nhất trong MỘT lượt: mở bằng một câu nối với điều khách vừa nói và tầm giá chung "
            "(vd \"em có 3 căn, từ 2,8 đến 5,3 tỷ\"), rồi MỖI căn một câu ngắn nêu điểm đáng chú ý nhất VỚI KHÁCH NÀY, kèm đường "
            "link của căn (chỉ dán URL, không viết chữ \"link\" phía trước). Chỉ có 1 căn thì nói căn đó. Không lặp lại máy móc yêu cầu của khách; không gạch đầu dòng, không dấu \"·\", không viết tắt "
            "\"P.\" \"Q.\". Tách tin (dòng trống) chỉ khi thật cần cho dễ đọc.\n"
            "  • Mã # CHỈ để ghi thao tác: KHÔNG nói mã ra lời, không viết dấu #. Không nói chữ \"rổ\".\n"
            "  • SUY LUẬN HỢP LÝ từ thông số CÓ THẬT trong dòng căn được, kèm chữ \"thường\": căn \"trong hẻm\" / \"hẻm xe hơi\" thì \"trong hẻm "
            "nên thường yên tĩnh hơn mặt tiền\"; căn \"mặt tiền\" mà khách muốn yên tĩnh thì nói thật là mặt tiền đường, thường ồn hơn. KHÔNG khẳng "
            "định chắc kiểu \"khu này yên tĩnh\", không thêm điều dòng căn không có.\n"
            "  • Căn ghi \"KHÁC khu vực\", \"VƯỢT ngân sách\", \"ÍT phòng ngủ\", \"CHƯA RÕ số phòng ngủ\", \"NHỎ hơn diện tích\" hay \"CHƯA RÕ "
            "có gần …\" thì nói thẳng điểm lệch đó, không giấu; chỉ đưa căn như vậy khi không có căn đúng. Tiện ích gần (trường, chợ…) CHỈ nói "
            "đúng tên trong dòng \"gần <tên> ~<m> m\" của căn — dòng căn không có thì KHÔNG nói gần, không đoán, không lấy tên trường / chợ nào "
            "khác. Giá mỗi m² chỉ nói khi dòng căn có \"≈ … triệu/m²\".\n"
            "  • Dòng căn ghi \"có … ảnh\" thì ảnh tự gửi kèm sau link, không cần nhắc; ghi \"CHƯA có ảnh\" thì sẽ KHÔNG có ảnh nào gửi kèm. Khách "
            "hỏi ảnh: làm đúng phần \"EM VỪA GHI LƯỢT NÀY\"; không có việc ảnh nào thì KHÔNG hứa gửi ảnh, KHÔNG hứa xin chủ nhà.\n"
            "  • Câu hỏi (nếu có) ở cuối tin, theo dòng dặn hỏi ở trên (hoặc mời xem thử căn nào — theo luật câu mời chốt ở khối GIỌNG). Khách vừa hỏi điều gì và em đã trả "
            "lời đủ, hoặc khách đang bận / hẹn sau, thì KHÔNG cần câu hỏi.\n"
            "  • Xưng hô GIỮ NGUYÊN như các lượt trước. Căn đã giới thiệu ở các tin trước thì KHÔNG nhắc lại, trừ khi khách hỏi.\n"
            + "\n".join(f"- {dong_can(c)}" for c in can) + "\n")


def khoi_can_lap_viec(can: list[dict]) -> str:
    """Khối căn cho lượt ĐỌC Ý (lập thao tác) phía mua — chỉ dòng căn để AI biết mã căn và điều dòng căn đã có (SRS-5.1zzzzzzz294). Lượt này
    không viết lời: phần dặn CÁCH NÓI của `khoi_can_cho_khach` (≈ 2.500 chữ, nằm sau dấu cache — tính tiền đủ mỗi lượt) không đưa vào."""
    if not can:
        return ""
    return ("\nCĂN ĐANG CÓ (bot đang giới thiệu cho khách; mã # chỉ để ghi khối \"mua\"; điều dòng căn đã ghi thì không phải hoi_chu_nha):\n"
            + "\n".join(f"- {dong_can(c)}" for c in can) + "\n")


def _cung_gio(cu: str | None, moi: str) -> bool:
    """Giờ AI ghi không thêm gì so với giờ đang ghi (các chữ / số của nó đã có, ĐÚNG THỨ TỰ: "3 giờ thứ 7" khác "7 giờ thứ 3") → không phải đổi giờ,
    khỏi báo admin thừa."""
    from .dia_danh import bo_dau
    tach = lambda s: re.findall(r"[0-9a-z]+", bo_dau(str(s or "")).lower())   # noqa: E731
    con = iter(tach(cu))
    return all(x in con for x in tach(moi))


def khoi_lich_lap_viec(lich: list[dict]) -> str:
    """Lịch xem còn hiệu lực cho lượt ĐỌC Ý (SRS-5.1zzzzzzz560) — chỉ có khi khách đang có lịch."""
    if not lich:
        return ""
    return ("\nLỊCH XEM KHÁCH ĐANG CÓ:\n"
            + "\n".join(f"- #{v.get('listing_code') or '?'}: \"{v.get('time_text') or '?'}\" ({'đã chốt' if v.get('status') == 'confirmed' else 'chờ xác nhận'})"
                        for v in lich)
            + "\nKhách đổi hoặc nói rõ thêm giờ → hen_xem = giờ ĐẦY ĐỦ sau khi đổi (cả ngày lẫn giờ), ma_can = căn đó. Khách huỷ → huy_hen. Tin này "
              "không nói tới lịch → bỏ trống cả hai.\n")


def goi_toi(pronoun: str | None, ten: str | None = None) -> tuple[str, str]:
    """(cách gọi khách, cách bot tự xưng) — một nguồn ở `xung_ho.goi_toi` (SRS-5.1zzzzzzz214: khách xưng em / cháu thì bot xưng anh / chị /
    cô / chú theo tên trợ lý `ten`, không còn "mình")."""
    return _goi_toi(pronoun, ten)


def khoi_lich_dang_cho(lich: list[dict] | None, pronoun: str | None = None, ten: str | None = None) -> str:
    """Khối đưa lịch hẹn xem ĐÃ GHI cho model phía mua (SRS-5.1zzzzzzz157). Chat chị Ngân 23/10: khách chỉ nói "ngày nào cũng rảnh", "chiều",
    "4h", bot tự viết "chiều nay" rồi "xác nhận giúp em 4 giờ chiều nay…", khách đáp "có" thì bot hỏi "ngày nào" — tự mâu thuẫn vì model không
    thấy lịch đã ghi gì và tự thêm "nay"."""
    if not lich:
        return ""
    dong = "\n".join(f"- #{x.get('listing_code') or '?'}: \"{x['time_text']}\"" for x in lich if x.get("time_text"))
    goi, toi = goi_toi(pronoun, ten)
    mau = cau_mau.cau("xac_nhan_lich", goi, toi=toi, gio="<ngày giờ khách đã nói>", can="<đường / khu của căn>")   # sửa ở CRM (SRS-5.1zzzzzzz158)
    return ("\nLỊCH HẸN XEM ĐÃ GHI (đọc kỹ trước khi hỏi giờ / ngày; chữ trong ngoặc là đúng những gì khách đã nói):\n" + dong + "\n"
            "  • CHỈ nói ngày (hôm nay / chiều nay / ngày mai / thứ …) khi chữ ở trên hoặc lời khách có ngày đó. Khách mới nói \"chiều\" hay \"4h\" "
            "thì CHƯA có ngày — KHÔNG tự thêm \"nay\", hỏi ngày MỘT câu ngắn; khách nói ngày nào cũng được thì gợi ý MỘT ngày gần nhất cho khách "
            "gật.\n"
            "  • Đã đủ ngày VÀ giờ thì chốt, KHÔNG hỏi lại ngày / giờ; xác nhận đúng MỘT lần bằng NGUYÊN VĂN câu mẫu: \"" + mau + "\" (thay "
            "chỗ <…> bằng đúng chữ ngày giờ khách đã nói và tên đường / khu của căn; không hỏi \"có phù hợp không\"). Khách đã đáp \"có / đúng\" "
            "thì cảm ơn ngắn và nói người phụ trách sẽ gọi xác nhận, nhắc khách \"chú ý điện thoại\" (KHÔNG viết \"chú ý máy\", không dùng chữ "
            "\"máy\") — không hỏi thêm ngày giờ.\n"
            "  • Lịch mới ghi chờ xác nhận: KHÔNG nói đã chốt với chủ nhà.\n"
            "  • Khách chỉ đáp ngắn đồng ý / cảm ơn (ok, vâng, ừ, ok ok…) mà KHÔNG thêm thông tin mới, và trong lời em trước đó ĐÃ xác nhận lịch "
            "(hoặc đã nói người phụ trách sẽ gọi): đáp đúng MỘT câu rất ngắn (vd \"Vâng ạ.\") — KHÔNG lặp lại câu xác nhận, KHÔNG nhắc lại ngày giờ "
            "hay căn, KHÔNG nhắc lại người phụ trách sẽ gọi, KHÔNG hỏi thêm câu nào. Khách gõ \"ok\" nhiều lần thì mỗi lần vẫn chỉ một câu ngắn, "
            "không dài ra, không lặp nguyên văn câu trước.\n")


def khoi_viec_vua_ghi(viec: list[str]) -> str:
    if not viec:
        # SRS-5.1zzzzzzz153: lượt không ghi gì thì cũng phải DẶN — bản trước im lặng nên model tự nói "em chuyển lịch cho chủ nhà rồi / giữ sẵn
        # lịch rồi" (ảnh chat chị N. 23/10) trong khi DB không có lịch hẹn nào, không ai được báo.
        return ("\nLƯỢT NÀY EM CHƯA GHI VIỆC GÌ lên hệ thống: TUYỆT ĐỐI KHÔNG nói đã chuyển / đã báo / đã giữ / đã xếp lịch, không nói chủ nhà hay "
                "admin đã nhận được gì, không hứa sẽ hỏi chủ nhà hay báo lại việc chưa ghi (dữ kiện tự nhắn khi có căn mới ở khối CĂN ĐANG RAO thì được nói). Khách muốn xem nhà mà còn thiếu căn nào hoặc ngày giờ nào thì hỏi đúng chỗ thiếu "
                "bằng MỘT câu ngắn.\n")
    return ("\nEM VỪA GHI LƯỢT NÀY (nói đúng các việc này, không hứa thêm việc khác): " + "; ".join(viec) + ".\n"
            "Cả lượt tối đa MỘT câu hỏi: việc nào ở trên dặn hỏi thì câu đó THAY câu hỏi nhu cầu.\n")


def khoi_cau_hoi_cho(cau: list[dict], vai_mua: bool = False) -> str:
    """Cho người rao: các câu khách hỏi đang chờ họ trả lời (có id để lượt lập thao tác chỉ đúng câu). `vai_mua`: người này đang nói chuyện tìm mua
    — form mua không có đoạn luật TRẢ LỜI CÂU KHÁCH HỎI nên dặn một dòng ở đây (chỉ khi có câu chờ, SRS-5.1zzzzzzz560)."""
    if not cau:
        return ""
    return ("\nCÂU KHÁCH MUA ĐANG HỎI CHỦ NHÀ (chờ trả lời):\n"
            + "\n".join(f"- id={c['id']} · căn #{c.get('code')}: \"{c.get('question')}\"" for c in cau) + "\n"
            + ("Khách mua này cũng là CHỦ các căn trên: tin vừa nhắn trả lời đúng câu nào → tra_loi_khach_hoi (id câu, nguyên văn câu trả lời); không thì "
               "bỏ trống.\n" if vai_mua else ""))
