"""Supabase-backed ConversationStore — Single Source of Truth for AOND.

Persists sellers, conversations, listings, and leads directly to Supabase Postgres
so that deleting or editing a record on the Web CRM (aioinhadat.vercel.app/admin)
immediately syncs to the Zalo Bot in real time without stale state.

Falls back gracefully to SQLite if Supabase credentials are not supplied.
"""
from __future__ import annotations

import json
import logging
import os
import copy
import difflib
import queue
import re
import threading
import time
import urllib.error
import urllib.request
import urllib.parse
import uuid
from datetime import datetime, timezone
from typing import Callable, Any, TYPE_CHECKING

from .chu import doc_so
from .ket_noi import cung_luc, mo
from .kho_anh import BUCKET_CONG_KHAI, BUCKET_RIENG, la_uuid
from .mua import KhoNguoiMua
from .revenue import ti_le_phi_chot
from .sdt import che_so_ca_nhan
from .prompts import FIELD_LABELS, nhan_o_ngan
from .diem_boa import KHOA_LUU, chuoi_luu
from .schema import HOUSE_TYPES, LOAI_PHAP_LY, O_NOI_BO, TYPE_TO_GROUP, Property, dien_tich_tu_kich_thuoc, so_met

# Số câu chuẩn tối đa đưa vào prompt (SRS-5.1zzzzzzz180). Mỗi dòng ≈ 300–900 ký tự; khối nằm trong phần cache nên 16 dòng chỉ là
# vài nghìn token ĐỌC CACHE mỗi lượt. Tăng nữa thì đo `cache_read_tokens` ở bot_usage_model trước.
CAU_CHUAN_TOI_DA = 16
from .tin_goc import gom_tin_goc
from .assistants import assign_assistant
from .dia_danh import bo_dau, chon_phuong_da_goi_ten, phuong_cu_chia, so_phuong_cu

if TYPE_CHECKING:
    from .engine import Conversation, Listing
    from .revenue import SellerRole

log = logging.getLogger("aioi.supabase_store")


# 18/10/2026: cột `sellers.seller_type` trên Supabase mang mã của CRM / lõi cũ (`ccrb`, `nmg`), còn engine cần `SellerRole`
# (`chu_nha`, `moi_gioi`…). Nạp chuỗi trần vào `Conversation.user_type` làm `_build_result` sập ở `.value` (AttributeError → 500,
# bot im với khách thật). Mọi đường nạp vai từ Supabase đi qua hàm này.
_SELLER_TYPE_SANG_VAI = {"ccrb": "chu_nha", "nmg": "moi_gioi"}


def _ma_tin(li) -> str:
    """Mã tin trên DB của một căn — cùng luật `engine.Listing.ma_tin` (SRS-5.1zzzzzzz268); đọc thẳng ô để chạy cả với căn giả trong test."""
    f = getattr(getattr(li, "prop", None), "fields", None) or {}
    return str(f.get("_ma_tin") or str(li.listing_id)[:8]).upper()


def vai_tu_seller_type(raw: Any) -> "SellerRole":
    from .revenue import SellerRole

    ma = str(raw or "").strip().lower()
    ma = _SELLER_TYPE_SANG_VAI.get(ma, ma)
    try:
        return SellerRole(ma)
    except ValueError:
        return SellerRole.UNKNOWN


# 18/10/2026 (SRS-5.1zzzzzzz37): `save` từng đọc `li.prop.dien_tich` / `li.prop.gia` — `Property` không có hai thuộc tính đó
# (giá trị nằm trong `prop.fields`), nên MỌI lượt có tin văng AttributeError và tin người bán không bao giờ vào bảng `listings`.
# Giá gửi CHUỖI GỐC vào `price_raw`: trigger `listings_set_price_vnd` tính `price_vnd` bằng `parse_vnd` (luật tiền một nguồn,
# không đổi tiền ở Python). `legal_status` = mã loại giấy AI đọc (`schema.LOAI_PHAP_LY`, khoá ngoại bảng `loai_phap_ly`). `status`
# chỉ đặt lúc TẠO tin (`cho_thong_tin`; trigger `listings_quyet_dinh_dang_tin` tự lên `dang_ban` khi đủ) — `dang_rao` cũ không
# có trong CHECK, và ghi đè mỗi lượt sẽ xoá trạng thái admin đặt trên CRM (`an`, `da_chot`).
# Cột thông số `listings` lấy từ `boc_thong_so` (cùng bộ cột `ap_thong_so` của DB nhận), trừ legal_status (mã AI đọc, `ma_phap_ly`) và
# rent_income_vnd (chỉ tin bán, đọc tiền là việc của parse_vnd).
COT_THONG_SO = ("frontage_m", "length_m", "rear_width_m", "legal_area_m2", "built_area_m2", "alley_width_m",
                "distance_to_street_m", "floors", "floors_text", "floor", "bedrooms", "bathrooms", "year_built",
                "has_completion", "has_elevator", "car_in_house", "corner_lot", "negotiable", "access_type",
                "planning_status", "furnishing", "direction")
_O_KHONG_PHAI_THONG_SO = {"uu_the", "dia_chi", "duong", "phuong", "quan", "gan_nga_tu", "du_an", "ma_so_can", "unit_type", "gia",
                          "loai_hinh", "phap_ly", "hinh_anh", "ly_do_ban", "trang_thai", "phi_gui_xe", "yeu_cau_xe_hoi",
                          # SRS-5.1zzzzzzz116: chuyện thanh toán / thuế phí / hợp đồng thuê, không phải thông số căn
                          "thue_phi", "thanh_toan", "hd_thue_con", "thu_nhap_thue", "co_hdt",
                          "dai_m", "hau_m"}   # SRS-5.1zzzzzzz409: số AI bóc, ghi thẳng cột ở `_thong_so`
# Nhãn ô là chữ CỦA MÌNH, không phải lời khách — mà `boc_thong_so` dò chữ khoá trên cả chuỗi "nhãn: giá trị". Soát 20/10/2026
# (SRS-5.1zzzzzzz85: gọi boc_thong_so("<nhãn>: x") cho mọi nhãn FIELD_LABELS) — 10/74 nhãn tự bật một cột dù giá trị vô nghĩa: tin đất
# "giá chỉ áp dụng trong tháng 10" lên web thành "thương lượng"; "vị trí mặt tiền hay hẻm: hẻm 3m" → mặt tiền; "căn thường hay căn
# góc: căn thường" → căn góc; "thang máy di chuyển: không có" → có thang máy; "bề ngang mặt tiền: 4m" → mặt tiền. Các ô đó gửi giá trị
# trơn (ô bề ngang kèm chữ "ngang" để còn đọc ra số đo); phí gửi xe / yêu cầu xe hơi của người mua không phải thông số căn.
# `lo_gioi_duong` ghim "lộ giới đường" (SRS-5.1zzzzzzz95): nhãn ô cho người / AI đọc đổi chữ thì chữ gửi bộ đọc thông số của DB không đổi.
_O_MET = ("mat_tien", "lo_gioi_duong", "lo_gioi_hem")   # ô luôn tính bằng mét (bề ngang, độ rộng đường / hẻm)
NHAN_TRUNG_TINH = {"lo_gioi_hem": "", "mat_tien": "ngang", "lo_gioi_duong": "lộ giới đường", "thuong_luong": "", "can_goc": "", "thang_may": "",
                   "phap_ly_hoan_cong": "", "phap_ly_so_do": ""}

# Loại hình: mã lõi Python (schema.TYPE_TO_GROUP, 26 mã) → enum `listings.property_type` (12 mã của CRM) — SRS-5.1zzzzzzz68. Trước bản
# này save() ghi thẳng mã lõi: "nha_cap_4" (DB là "nha_cap4"), "chdv", "can_ho"… không có trong enum → PostgREST 22P02, cả dòng tin
# không ghi được. Mã không chắc thuộc loại nào (du_an, shophouse_du_an) thì không ghi cột — để DB giữ giá trị đang có.
LOAI_SANG_DB = {
    "nha_pho": "nha_pho", "nha_cap_4": "nha_cap4", "biet_thu": "biet_thu", "chung_cu": "chung_cu", "can_ho": "chung_cu",
    "officetel": "chung_cu", "penthouse": "chung_cu", "dat": "dat", "dat_tho_cu": "dat", "dat_du_an": "dat",
    "dat_nong_nghiep": "dat_nong_nghiep", "dat_kinh_doanh": "dat_kinh_doanh", "dat_skc": "dat_kinh_doanh",
    "dat_tmd": "dat_kinh_doanh", "kho_xuong": "kho_xuong", "kho_bai": "kho_xuong", "nha_xuong": "kho_xuong",
    "phong_tro": "phong_tro", "toa_nha": "toa_nha", "chdv": "toa_nha", "khach_san": "toa_nha", "mat_bang": "mat_bang",
    "shophouse": "mat_bang", "chua_ro": "chua_ro",
}
DB_SANG_LOAI = {"nha_cap4": "nha_cap_4"}


# Tiền tố chung của tên dự án — "Khu đô thị Sala" và "Sala" là một; phần còn lại phải trùng hẳn (SRS-5.1zzzzzzz86).
_TIEN_TO_DU_AN = re.compile(r"^(khu do thi|khu dan cu|khu can ho|kdc|kdt|du an|chung cu|can ho|cao oc|toa nha)\s+")


def _khoa_ten_du_an(ten: str | None) -> str:
    t = re.sub(r"[^a-z0-9]+", " ", bo_dau(str(ten or ""))).strip()
    return re.sub(r"\s+", "", _TIEN_TO_DU_AN.sub("", t))


_SO_NHA = re.compile(r"^\s*(?:so\s+|so nha\s+)?(\d+[a-z]?(?:\s*/\s*\d+[a-z]?)*)\b")


def cung_dia_chi_du_an(dia_chi: str | None, duong: str | None, dia_chi_du_an: str | None) -> bool:
    """Địa chỉ khách nêu CHÍNH LÀ địa chỉ dự án trong kho (SRS-5.1zzzzzzz232): cùng số nhà mở đầu VÀ tên đường của căn có trong địa chỉ dự án.
    "200 đường 3 Tháng 2" ≡ "200 Đường 3 Tháng 2, Phường 12…"; "198 Trương Đình Hội" ≠ "58A Trương Đình Hội…" (chỉ cùng đường). Bỏ dấu,
    không phân biệt hoa thường; thiếu số nhà ở một bên → False."""
    a, b = bo_dau(str(dia_chi or "")).lower(), bo_dau(str(dia_chi_du_an or "")).lower()
    ma, mb = _SO_NHA.match(a), _SO_NHA.match(b)
    d = re.sub(r"\s+", " ", bo_dau(str(duong or "")).lower()).strip()
    if not (ma and mb and len(d) >= 4):
        return False
    so = lambda m: re.sub(r"\s+", "", m.group(1))
    return so(ma) == so(mb) and d in re.sub(r"\s+", " ", b)


def cung_ten_du_an(khach: str | None, kho: str | None) -> bool:
    """Tên dự án khách nói và tên trong kho là MỘT dự án: bỏ dấu, bỏ tiền tố chung, trùng hẳn. "LakeView City" ≡ "Lakeview city";
    "Vinhomes Grand Park" ≠ "Glory Heights - Vinhomes Grand Park" (toà con — không đoán)."""
    a, b = _khoa_ten_du_an(khach), _khoa_ten_du_an(kho)
    return bool(a) and a == b


_TU_CHUNG_DU_AN = frozenset({"khu", "nha", "pho", "can", "ho", "chung", "cu", "du", "an", "dan", "do", "thi", "cao", "oc", "toa", "city",
                            "garden", "residence", "apartment", "tower", "block", "project", "villa", "shophouse", "phan", "dat", "nen"})


def _tu_ten_du_an(ten: str | None) -> list[str]:
    """Từ lõi của tên dự án: bỏ dấu, dính nháy ("Ny'ah" → "nyah"), bỏ từ chung (khu / nhà / phố / city…), từ ≥ 4 ký tự."""
    t = re.sub(r"[^a-z0-9 ]+", " ", bo_dau(str(ten or "")).replace("'", "").replace("’", ""))
    return [w for w in t.split() if len(w) >= 4 and w not in _TU_CHUNG_DU_AN]


def ten_gan_giong_du_an(khach: str | None, kho: str | None) -> bool:
    """Tên khách nói GẦN GIỐNG tên trong kho (SRS-5.1zzzzzzz181): có một từ lõi của khách trùng / chỉ lệch ≤ 1 ký tự với một từ lõi của kho
    ("NYAL" ≈ "Nyah", từ lõi 4 ký tự lệch 1). Chỉ dùng khi ĐỊA CHỈ cũng khớp (cùng đường) — tên gần giống một mình không đủ để gắn."""
    a, b = _tu_ten_du_an(khach), _tu_ten_du_an(kho)
    return any(x == y or difflib.SequenceMatcher(None, x, y).ratio() >= 0.75 for x in a for y in b)


def ma_loai_db(loai: str | None) -> str | None:
    """Mã lõi → mã enum DB; None = không ghi cột."""
    return LOAI_SANG_DB.get(loai or "")


def loai_tu_db(loai_db: str | None, boc_tach: dict[str, Any] | None = None) -> str | None:
    """Mã enum DB → mã lõi; ô `loai_hinh` lõi đã ghi trong boc_tach (cụ thể hơn, vd chdv) đứng trước."""
    cu = (boc_tach or {}).get("loai_hinh")
    if isinstance(cu, str) and cu in TYPE_TO_GROUP:
        return cu
    return DB_SANG_LOAI.get(loai_db or "", loai_db) if loai_db else None


# Trạng thái tin: chữ của engine (STATUS_MAP) ↔ mã cột `listings.status` (SRS-5.1zzzzzzz63). Trước bản này save() không bao giờ ghi
# status — khách nói "bán rồi / ngưng rao" chỉ đổi trong bộ nhớ, web vẫn hiện tin.
TRANG_THAI_SANG_DB = {"đã bán": "da_chot", "đã cho thuê": "da_chot", "đã cọc": "da_coc",
                      "dừng bán": "an", "không rao": "an", "thôi đăng ký": "an"}
LICH_SU_TOI_DA = 1000   # số tin nạp lại sau khi lõi khởi động lại (trần một lần đọc của PostgREST)
DB_SANG_TRANG_THAI = {"da_chot": "đã bán", "da_coc": "đã cọc", "an": "không rao"}
_DB_DANG_HIEN = ("dang_ban", "dang_quan_tam", "da_coc")


def ma_phap_ly(fields: dict[str, Any]) -> str | None:
    """Mã `legal_status` = loại giấy AI đọc (`_phap_ly_trang_thai`, SRS-5.1zzzzzzz435): mã AI trùng mã cột, không còn bộ đọc chữ đoán mã.
    Chưa đọc / mơ hồ / chưa rõ → None (không ghi)."""
    tt = fields.get("_phap_ly_trang_thai")
    return tt if tt in LOAI_PHAP_LY else None


def hoan_cong_theo_ai(fields: dict[str, Any]) -> bool | None:
    """Cột `has_completion` theo AI (SRS-5.1zzzzzzz432): `_hoan_cong` đọc theo nghĩa; sổ đọc ra không có nhà (`_so_chua_co_nha`) là chưa hoàn
    công. Không rõ → None (giữ cột bộ đọc chữ)."""
    hc = fields.get("_hoan_cong")
    if hc == "da_hoan_cong":
        return True
    if hc == "chua_hoan_cong" or fields.get("_so_chua_co_nha"):
        return False
    return None


def loi_vao_tu_o(fields: dict[str, Any], tu_chu: str | None) -> dict[str, Any]:
    """Cột `access_type` theo ô `_duong_vao` AI đọc nghĩa (SRS-5.1zzzzzzz431: một nguồn — trước bản này chat đọc `_duong_vao`, còn cột do
    `boc_thong_so` dò chữ, hai bên lệch thì so sánh "cùng lối vào" và câu hỏi lợi thế nói hai điều khác nhau). Bộ đọc chữ chỉ được góp
    độ chi tiết AI không phân (hẻm xe tải / xe máy) khi CÙNG phía mặt tiền / hẻm. AI chưa rõ → giữ cột bộ đọc chữ."""
    dv = fields.get("_duong_vao")
    if dv == "mat_tien":
        return {"access_type": "mat_tien"}
    if dv == "hem_xe_hoi":
        return {"access_type": "hem_xe_tai" if tu_chu == "hem_xe_tai" else "hem_xe_hoi"}
    if dv == "hem":
        return {"access_type": tu_chu if tu_chu in ("hem_xe_tai", "hem_xe_hoi", "hem_xe_may") else "hem"}
    return {}


def cot_tu_o(fields: dict[str, Any]) -> dict[str, Any]:
    """Cột thông số đọc THẲNG từ ô AI đã bóc khi giá trị có khuôn rõ (SRS-5.1zzzzzzz285): `nam_xay` → `year_built` (năm 4 chữ số), `dien_tich_nha`
    → `built_area_m2` (cả ô là MỘT con số m²). Soát DB 29/10: tin có `nam_xay: 2015`, `dien_tich_nha: 150` mà hai cột trống — bộ đọc chữ
    `boc_thong_so` của DB chỉ nhận "xây 2015" / "diện tích sàn 150m2", nhãn ô gửi sang không khớp. Đây là đọc khuôn số, không đoán ý (ý đã do AI
    đọc vào ô); ô không đúng khuôn ("xây kín đất", "2015 sửa 2020") thì bỏ, để bộ đọc DB xét."""
    from datetime import date
    ra: dict[str, Any] = {}
    nam = re.fullmatch(r"\s*(?:năm\s*)?((?:19|20)\d{2})\s*", str(fields.get("nam_xay") or ""), re.IGNORECASE)
    if nam and 1950 <= int(nam.group(1)) <= date.today().year:
        ra["year_built"] = int(nam.group(1))
    dt = re.fullmatch(r"\s*(\d+(?:[.,]\d+)*)\s*(?:m2|m²|m\s*vuông)?\s*", str(fields.get("dien_tich_nha") or ""), re.IGNORECASE)
    if dt:
        so = doc_so(dt.group(1)) or 0
        if 5 <= so <= 100_000:
            ra["built_area_m2"] = int(so) if so.is_integer() else so
    return ra


def ma_trang_thai(trang_thai: str | None, db_hien_tai: str | None) -> str | None:
    """Mã `listings.status` cần ghi, hoặc None = để nguyên (trigger `listings_quyet_dinh_dang_tin` tự quyết cho_thong_tin ↔ dang_ban).
    "đã cọc" chỉ áp cho tin ĐANG HIỆN — tin chưa duyệt bản nháp không vì "cọc rồi" mà lên web. "đang bán" trên tin đang ẩn / đã chốt /
    đã cọc → về cho_thong_tin để trigger xét lại điều kiện lên web (đủ giá · diện tích · phường + khách đã duyệt)."""
    ma = TRANG_THAI_SANG_DB.get(trang_thai or "")
    if ma == "da_coc" and db_hien_tai not in _DB_DANG_HIEN:
        return None
    if ma:
        return None if ma == db_hien_tai else ma
    if db_hien_tai in ("an", "da_chot", "da_coc"):
        return "cho_thong_tin"
    return None


def trang_thai_tu_db(ma: str | None, la_thue: bool = False) -> str:
    chu = DB_SANG_TRANG_THAI.get(ma or "", "đang bán")
    return "đã cho thuê" if chu == "đã bán" and la_thue else chu


def trang_thai_ve_phien(conv: Any, li: Any, doi: str | None, ma_db: str | None) -> None:
    """Sau khi ghi: DB là nguồn trạng thái — đưa về căn vừa lưu và căn cùng id ở phiên thật khi `conv` là bản chụp (SRS-5.1zzzzzzz559).
    Lời khách chưa áp được ("đã cọc" khi tin chưa hiện) giữ lại chờ lần ghi sau."""
    ma_doi = TRANG_THAI_SANG_DB.get(doi or "")
    for x in [li, *(g for g in getattr(conv, "_goc", conv).listings if g is not li and g.listing_id == li.listing_id)]:
        if x.doi_trang_thai == doi and ma_doi in (None, ma_db):
            x.doi_trang_thai = None
        if x.doi_trang_thai is None and TRANG_THAI_SANG_DB.get(x.status) != (ma_db if ma_db in DB_SANG_TRANG_THAI else None):
            x.status = trang_thai_tu_db(ma_db, x.prop.is_rental)
def so_m2(fields: dict[str, str], thue: bool = False) -> float | None:
    """Diện tích (m²) cột `listings.area_m2`: ĐẤT trước (`dien_tich_dat`), rồi `dien_tich`, rồi `kich_thuoc`. Ô mang dạng ngang x dài
    ("4,5x11") thì tính tích — bắn thử 19/10: `dien_tich_dat` = "4,5x11" thành 4,5 m², `dien_tich` = sàn 170 m² thành diện tích
    đất (SRS-5.1zzzzzzz73). Tin CHO THUÊ: diện tích SỬ DỤNG (sàn) trước — người thuê tìm theo chỗ ở được, và tiêu đề tin thuê ghi số
    đó (chat tester 20/10: tiêu đề 35m², web 18m² đất 4 × 4,5; SRS-5.1zzzzzzz91, [giả định BA])."""
    for k in (("dien_tich_nha", "dien_tich", "dien_tich_dat") if thue else ("dien_tich_dat", "dien_tich")):
        s = str(fields.get(k) or "")
        # SRS-5.1zzzzzzz530 (audit luồng rao bán 20/11, kịch bản H): ô `dien_tich` = "4x16" lên cột thành 4 m² (lấy số đầu) — docstring
        # nói tính tích mà code không làm. Ô dạng ngang x dài (không kèm số m² riêng) → tích; có số m² ghi rõ thì dùng số m² đó.
        m2 = re.search(r"(\d+(?:[.,]\d+)*)\s*(?:m2|m²|m\s*vuông|mét vuông|met vuong)", s, re.I)
        nhan = re.search(r"(\d+(?:[.,]\d+)?)\s*m?\s*[x×*]\s*(\d+(?:[.,]\d+)?)", s, re.I)
        if nhan and not m2:
            v = float(nhan.group(1).replace(",", ".")) * float(nhan.group(2).replace(",", "."))
            if 5 <= v <= 100000:
                return round(v, 1)
        # SRS-5.1zzzzzzz544 (audit ECC chat Zalo P1-8): ô không có m² cũng không có "x" mà mang HAI số trở lên ("ngang 4 dài 16") thì số đầu
        # là bề ngang, không phải diện tích — bản trước lên web 4 m². Chỉ nhận số trơn khi ô có ĐÚNG một số; không thì sang ô kế / tính từ
        # số AI bóc (`dien_tich_tu_kich_thuoc`).
        # SRS-5.1zzzzzzz545 (rà lại 544): ô hai số mà số đầu đúng là diện tích ("80 (công nhận 75)") vẫn lấy số đầu — chỉ bỏ khi số đầu nhỏ hơn
        # 10 (không thể là diện tích một căn) hoặc trùng bề ngang / dài / hậu AI đã bóc (là kích thước).
        so = re.findall(r"\d+(?:[.,]\d+)*", s)
        kich_thuoc = {x for x in (so_met(fields.get(k)) for k in ("mat_tien", "dai_m", "hau_m")) if x}
        if m2:
            v = doc_so(m2.group(1)) or 0
        elif so:
            v = doc_so(so[0]) or 0
            if len(so) >= 2 and (v < 10 or v in kich_thuoc):
                continue
        else:
            continue
        if v > 0:
            return v
    uoc = dien_tich_tu_kich_thuoc(fields)   # SRS-5.1zzzzzzz409: từ số AI bóc (ngang / dài / hậu), không dò chuỗi
    return float(uoc.removeprefix("khoảng ")[:-2]) if uoc else None


def o_tu_cot(row: dict, loai: str | None) -> dict[str, str]:
    """Ô tin suy từ CỘT của dòng `listings` (SRS-5.1zzzzzzz257). Tin nhập từ CRM / admin / bài bắn thử có cột đường, phường, quận, giá… mà
    `boc_tach` trống — lõi nạp vào thấy căn rỗng, chủ nhà vừa trả lời câu khách mua hỏi xong bị hỏi "căn này nằm ở đường nào". Chỉ dùng để
    LẤP ô `boc_tach` thiếu (ô đã có giữ nguyên). Diện tích chỉ lấy với loại một diện tích — nhà phố / biệt thự / cấp 4 có đất và sàn, cột
    `area_m2` không nói là loại nào."""
    def chu(v: Any) -> str:
        if v is None or isinstance(v, bool):
            return ""
        if isinstance(v, float) and v.is_integer():
            v = int(v)
        return str(v).strip()
    ra = {k: chu(row.get(c)) for k, c in (("duong", "street"), ("phuong", "ward"), ("quan", "district"), ("dia_chi", "location_raw"),
                                          ("gia", "price_raw"), ("so_phong_ngu", "bedrooms"), ("so_tang", "floors_text"))}
    if loai not in HOUSE_TYPES and chu(row.get("area_m2")):
        ra["dien_tich"] = f"{chu(row.get('area_m2'))} m²"
    if row.get("legal_status") in LOAI_PHAP_LY:   # SRS-435: cột và ô loại giấy là một mã — tin tạo ngoài chat cũng có loại giấy
        ra["_phap_ly_trang_thai"] = row["legal_status"]
    return {k: v for k, v in ra.items() if v}


class SupabaseConversationStore(KhoNguoiMua):
    """Persistent ConversationStore storing state in Supabase REST API (PostgreSQL).
    Implements ConversationStore protocol: save, load, reset.
    """

    def __init__(
        self,
        url: str | None = None,
        key: str | None = None,
        fallback_store: Any | None = None,
    ):
        base_url = (url or os.environ.get("SUPABASE_URL", "https://rqxmmqmctpklqcmbfxuj.supabase.co")).rstrip("/")
        if not base_url.endswith("/rest/v1"):
            self.url = f"{base_url}/rest/v1"
        else:
            self.url = base_url
        self.key = key or os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
        self.fallback = fallback_store
        self._seller_cache: dict[str, str] = {}
        self._conv_cache: dict[str, str] = {}
        self._anh_da_ghi: set[str] = set()   # "bucket/khoá" đã có dòng listing_media — khỏi gửi lại mỗi lượt
        self._thong_so_nho: dict[tuple[str, str], dict[str, Any]] = {}   # (loại, chữ đã gửi) → cột thông số boc_thong_so trả
        self._cau_chuan_nho: tuple[float, list[dict[str, Any]]] | None = None   # (lúc đọc, dòng) — đọc lại sau 60 giây
        self._du_an_nho: dict[str, dict[str, Any] | None] = {}   # tên dự án khách nói → dòng `projects` khớp rõ (hoặc None)
        self._active_da_ghi: dict[str, str] = {}   # seller_id → id căn đang nói đã ghi lên sellers.active_listing_id

    @property
    def is_configured(self) -> bool:
        return bool(self.url and self.key)

    # --- HTTP Helpers ----------------------------------------------------

    def _request(self, method: str, endpoint: str, data: dict | list | None = None, prefer: str | None = None) -> Any:
        full_url = f"{self.url}/{endpoint}"
        body = json.dumps(data).encode("utf-8") if data is not None else None
        headers = {
            "apikey": self.key,
            "Authorization": f"Bearer {self.key}",
            "Content-Type": "application/json",
        }
        if prefer:
            headers["Prefer"] = prefer
        req = urllib.request.Request(full_url, data=body, headers=headers, method=method)
        with mo(req, timeout=8) as resp:
            content = resp.read()
            if content:
                try:
                    return json.loads(content.decode("utf-8"))
                except Exception:
                    return None
            return None

    def _get(self, endpoint: str) -> list[dict]:
        res = self._request("GET", endpoint)
        return res if isinstance(res, list) else []

    def _post(self, endpoint: str, data: dict, prefer: str = "return=representation") -> list[dict]:
        res = self._request("POST", endpoint, data=data, prefer=prefer)
        return res if isinstance(res, list) else []

    def _dia_ban(self, fields: dict[str, str]) -> tuple[str | None, str | None, str]:
        """(phường mới = wards.ten_day_du, quận cũ) từ chữ khách gõ — nhận cả kiểu trước gộp ("P.1, Q.5") và sau gộp ("Phường Chợ
        Quán") qua `rpc/chuan_dia_ban` (20261018e, SRS-5.1zzzzzzz39). Phường cũ bị chia (mo_ho) / không nhận ra → không ghi phường;
        lỗi mạng → không ghi gì (cột cũ giữ nguyên)."""
        chu = ", ".join(str(fields[k]) for k in ("dia_chi", "phuong", "quan") if fields.get(k))
        phuong, quan = self._chuan_dia_ban(chu)
        if not phuong:
            phuong = self._phuong_chia_da_chon(chu, fields, quan)
        he_thong = fields.get("_phuong_he_thong") in ("so_nha", "hem")   # SRS-5.1zzzzzzz236: phường hệ thống tra theo số nhà / hẻm → nguồn suy đoán
        if not phuong and " / " in str(fields.get("phuong") or ""):
            # SRS-5.1zzzzzzz214 mục 8: ô phường "A / B" do hệ thống ghi tạm (khách không chọn) — cột `ward` chỉ chứa MỘT tên chuẩn (20261009b) nên
            # lấy phường đầu tra được; nguồn là suy đoán. Ô tin vẫn giữ cả hai để bản tin / admin thấy.
            for phan in str(fields["phuong"]).split(" / "):
                p2, q2 = self._chuan_dia_ban(", ".join(x for x in (phan.strip(), fields.get("quan") or quan) if x))
                if p2:
                    phuong, quan, he_thong = p2, quan or q2, True
                    break
        # Nguồn phường (cột `ward_source`, SRS-5.1zzzzzzz89): tra từ chữ khách gõ = khách nói; lấy theo dự án / ghi tạm = suy đoán.
        nguon = "chu_xac_nhan" if phuong and not he_thong else "suy_doan"
        # Căn hộ trong dự án: khách thường chỉ nói tên dự án — lấy phường theo địa chỉ dự án trong kho (SRS-5.1zzzzzzz41), chỉ
        # khi tên khớp rõ một dự án (`_du_an`, SRS-5.1zzzzzzz86 — bản trước lấy dòng đầu của tìm gần đúng).
        # Cột phường của dự án (đã là tên chuẩn) tra TRƯỚC, chữ địa chỉ dài chỉ là lưới đỡ (SRS-5.1zzzzzzz87): bắn thử KB5 20/10 —
        # địa chỉ Ny'ah ghi "Phường Phú Định (Phường 16, Quận 8 cũ)", đọc chung với cột phường thành hai phường → `mo_ho`, tin
        # không bao giờ có phường, bot hỏi phường mãi dù kho đã biết.
        d = self._du_an(fields)
        if not phuong and d:
            phuong, q2 = self._phuong_cua_du_an(d)
            quan = quan or q2
        return phuong, quan, nguon

    def _phuong_cua_du_an(self, d: dict[str, Any]) -> tuple[str | None, str | None]:
        """(phường mới, quận) của một dự án trong kho — MỘT chỗ cho `_dia_ban` và `phuong_theo_du_an`. Toạ độ dự án TRƯỚC: RPC `phuong_tai_diem`
        trả phường MỚI chứa điểm ({N}, bắn thử 12/11: căn hộ Vinhomes Grand Park — kho ghi phường cũ "Long Thạnh Mỹ, Quận 9" trước sáp nhập,
        tra chữ không ra phường nào, tin kẹt "chưa lên web", bot đòi số nhà của căn hộ; toạ độ dự án ra đúng "Phường Long Bình"). Dự án chưa có
        toạ độ (≈ 7 % kho) mới đọc chữ cột phường / địa chỉ dự án như trước (SRS-5.1zzzzzzz87)."""
        if d.get("lat") is not None and d.get("lng") is not None:
            try:
                ra = self._nho_tra("phuong_tai_diem", f"{d['lat']},{d['lng']}", lambda: self._request(
                    "POST", "rpc/phuong_tai_diem", data={"p_lat": float(d["lat"]), "p_lng": float(d["lng"])}))
                ten = ra if isinstance(ra, str) else (ra[0] if isinstance(ra, list) and ra else None)
                if isinstance(ten, str) and ten.strip():
                    p, q = self._chuan_dia_ban(ten.strip())
                    if p:
                        return p, q
            except Exception as e:  # noqa: BLE001 — tra toạ độ hỏng thì đọc chữ địa chỉ dự án
                log.warning("phường theo toạ độ dự án lỗi: %s", type(e).__name__)
        quan = None
        for khoa in (("ward", "district"), ("location_raw", "ward", "district")):
            chu = ", ".join(str(d[k]) for k in khoa if d.get(k))
            if not chu:
                continue
            p, q = self._chuan_dia_ban(chu)
            quan = quan or q
            if p:
                return p, quan
        return None, quan

    def _phuong_chia_da_chon(self, chu: str, fields: dict[str, Any], quan_cu: str | None) -> str | None:
        """Phường cũ đánh số ("phường 6") bị chia về nhiều phường mới → `chuan_dia_ban` trả `mo_ho` và KHÔNG ghi phường (SRS-5.1zzzzzzz191, chat anh
        Luận 26/10). Khi khách đã GỌI TÊN một trong các phường mới đó ("Gia Định") thì ghi phường ấy — địa chỉ cũ vẫn còn chữ "phường 6" nên DB
        cứ trả mơ hồ dù khách đã chọn. Không nêu tên phường nào / nêu hơn một / thiếu quận → None (bot hỏi tiếp)."""
        so = so_phuong_cu(chu)
        quan = fields.get("quan") or quan_cu
        if so is None or not quan:
            return None

        def doc(bang: str, ts: dict) -> list:
            return self._get(f"{bang}?{urllib.parse.urlencode(ts)}")

        ung_vien = self._nho_tra("phuong_cu_chia", f"{so}|{quan}", lambda: phuong_cu_chia(doc, so, quan))
        if len(ung_vien) < 2:
            return None
        return chon_phuong_da_goi_ten(ung_vien, fields.get("phuong"))   # chỉ ô phường: tên đường có thể trùng tên phường

    def phuong_theo_du_an(self, fields: dict[str, Any]) -> str | None:
        """Phường (tên chuẩn) của dự án khách nói, khi tên khớp rõ một dự án trong kho — cùng đường với `_dia_ban` (SRS-5.1zzzzzzz93)."""
        d = self._du_an(fields)
        return self._phuong_cua_du_an(d)[0] if d else None

    def cau_chuan_mau(self) -> list[dict[str, Any]]:
        """Câu chuẩn người chấm đã sửa / đã chấm (bảng `cau_chuan`, SRS-5.1zzzzzzz88) làm ví dụ trong prompt. SRS-5.1zzzzzzz180: lấy tới
        `CAU_CHUAN_TOI_DA` dòng (trước 8 dòng mới nhất — chủ dự án 25/10: "460 dòng sao lại lấy 8"), câu SỬA TAY xếp trước câu chỉ chấm, rồi
        mới nhất trước; khối nằm trong phần prompt được cache nên thêm dòng gần như không tốn thêm tiền. Sửa ở CRM là bot đổi trong vòng
        60 giây, không cần cài lại. Lỗi đọc → [] (bot vẫn trả lời, không ví dụ)."""
        if not self.is_configured:
            return []
        nho = getattr(self, "_cau_chuan_nho", None)
        if nho and time.time() - nho[0] < 60:
            return nho[1]
        try:
            rows = self._get("cau_chuan?select=ngu_canh,cau_bot,cau_chuan,diem,ghi_chu&dung_lam_mau=eq.true"
                             "&or=(cau_chuan.not.is.null,diem.not.is.null)&order=cau_chuan.desc.nullslast,updated_at.desc"
                             f"&limit={CAU_CHUAN_TOI_DA}")
        except Exception as e:  # noqa: BLE001
            log.warning("cau_chuan_mau lỗi: %s", e)
            rows = nho[1] if nho else []
        self._cau_chuan_nho = (time.time(), rows)
        return rows

    def _du_an(self, fields: dict[str, Any]) -> dict[str, Any] | None:
        """Dự án trong kho `projects` mà tin thuộc về — MỘT chỗ quyết cho cả `project_id` lẫn phường theo dự án (SRS-5.1zzzzzzz86).
        Bắn thử 20/10: căn LakeView City / Masteri Thảo Điền có tên dự án trùng kho mà `project_id` không bao giờ được ghi (trang dự
        án không thấy tin), còn phường thì lấy từ dòng ĐẦU của `match_projects` (tìm gần đúng) — "Vinhomes Grand Park" có thể ra
        "Glory Heights - Vinhomes Grand Park" (một toà khác). Chỉ nhận khi tên khớp rõ (`cung_ten_du_an`); không chắc thì không gắn."""
        ten = str(fields.get("du_an") or "").strip()
        if not ten:
            return None
        # Chỉ nhớ lần TÌM RA (SRS-5.1zzzzzzz87): chat chị N. 20/10 nhắc "Nyah Phú Định" lúc dự án chưa nạp vào kho, lần hụt bị nhớ
        # tới khi lõi khởi động lại nên tin không bao giờ gắn `project_id` dù dự án vào kho 35 phút sau.
        # Lần HỤT nhớ 5 phút (SRS-5.1zzzzzzz96): `match_projects` mất 2–3 s mỗi lần (tối đa 7,4 s — pg_stat_statements 21/10), mỗi lượt
        # gọi 2–4 lần cho cùng tên chưa có trong kho; 5 phút vẫn ngắn hơn nhiều so với 35 phút của ca 20/10.
        hut = self.__dict__.setdefault("_du_an_hut", {})
        if self._du_an_nho.get(ten) is None and time.time() - hut.get(ten, 0) < 300:
            return None
        if self._du_an_nho.get(ten) is None:
            try:
                da = self._request("POST", "rpc/match_projects?select=id,name,location_raw,ward,district,lat,lng", data={"p_text": ten})
            except Exception as e:  # noqa: BLE001 — không gắn dự án lượt này, lượt sau thử lại
                log.warning("match_projects lỗi: %s", e)
                return None
            if len(self._du_an_nho) > 500:
                self._du_an_nho.clear()
            self._du_an_nho[ten] = next((x for x in (da if isinstance(da, list) else []) if cung_ten_du_an(ten, x.get("name"))), None)
            if self._du_an_nho[ten] is None:
                # Tên khác nhưng GẦN GIỐNG + cùng đường với đúng một dự án trong kho → gắn thẳng, không hỏi (SRS-5.1zzzzzzz181).
                gan = [x for x in self._du_an_cung_duong(fields) if ten_gan_giong_du_an(ten, x.get("name"))]
                self._du_an_nho[ten] = gan[0] if len(gan) == 1 else None
            if self._du_an_nho[ten] is None:
                if len(hut) > 500:
                    hut.clear()
                hut[ten] = time.time()
        return self._du_an_nho[ten]

    def _du_an_cung_duong(self, fields: dict[str, Any]) -> list[dict[str, Any]]:
        """Dự án trong kho có ĐỊA CHỈ chứa tên đường của căn (kho mogi: cả 2.361 dự án có `location_raw`), bỏ dự án khác phường khi cả hai
        biết phường. Tối đa 3 dòng; lỗi mạng → []."""
        duong = str(fields.get("duong") or "").strip()
        if len(duong) < 4:
            return []
        chu = re.sub(r"[*%,()&]", " ", duong).strip()
        try:
            dong = self._nho_tra("du_an_cung_duong", chu, lambda: self._get(
                f"projects?location_raw=ilike.*{urllib.parse.quote(chu)}*&select=id,name,ward,district,location_raw&limit=3"))
        except Exception as e:  # noqa: BLE001 — không gợi ý / không gắn lượt này
            log.warning("du_an_cung_duong lỗi: %s", e)
            return []
        phuong = _khoa_ten_du_an(str(fields.get("phuong") or ""))
        return [d for d in (dong if isinstance(dong, list) else [])
                if not (phuong and d.get("ward") and _khoa_ten_du_an(str(d["ward"])) != phuong)]

    _COT_DU_AN_MUA = ("id,name,developer,province,district,ward,location_raw,legal_status,handover_date,handover,status_text,"
                      "price_min,price_max,amenities,specs,unit_types,thong_tin")

    def tra_du_an(self, ten: str, theo_nghia: Callable[[str], list[dict]] | None = None) -> dict[str, Any]:
        """Khách MUA hỏi thông tin dự án → dữ kiện trong kho `projects` + kiến thức chủ dự án duyệt `du_an_kien_thuc` (SRS-5.1zzzzzzz184).
        `khop`: "ro" (tên trùng hẳn) · "gan" (đúng MỘT dự án gần tên — bot nhắc tên đầy đủ để khách xác nhận) · "nhieu" (từ hai dự án — hỏi
        lại, chưa kể) · "khong" (kho chưa có) · "loi" (tra lỗi mạng). Chỉ ĐỌC; không ghi gì lên DB. `theo_nghia` (SRS-5.1zzzzzzz185): khi tra theo
        chữ không ra dòng nào, hỏi vector nghĩa của kho (`TraDiaDanh.du_an_theo_nghia`) — kết quả vector KHÔNG BAO GIỜ là "ro", luôn để khách xác nhận."""
        ten = str(ten or "").strip()
        kq: dict[str, Any] = {"ten_khach": ten, "khop": "khong"}
        if len(ten) < 3:
            return kq
        try:
            ds = self._nho_tra("tra_du_an", ten, lambda: self._request(
                "POST", f"rpc/match_projects?select={self._COT_DU_AN_MUA}", data={"p_text": ten}))
        except Exception as e:  # noqa: BLE001 — bot nói thật là tra lỗi, không đoán
            log.warning("tra_du_an lỗi: %s", e)
            kq["khop"] = "loi"
            return kq
        ds = [x for x in (ds if isinstance(ds, list) else []) if isinstance(x, dict)]
        if not ds and len(ten) >= 4:
            # `match_projects` đòi tên dự án nằm trọn trong chữ khách ("Masteri" một mình không ra dòng nào dù kho có "Masteri Thảo Điền"):
            # thử khớp MỘT PHẦN tên — có đúng một dự án thì "gan", từ hai thì hỏi lại, không có mới nói kho chưa có.
            try:
                ds = [x for x in self._get(f"projects?name=ilike.*{urllib.parse.quote(re.sub(r'[*%,()&]', ' ', ten).strip())}*"
                                           f"&select={self._COT_DU_AN_MUA}&order=priority.asc.nullslast&limit=4") if isinstance(x, dict)]
            except Exception as e:  # noqa: BLE001 — coi như kho chưa có, bot nói thật
                log.warning("tra_du_an khớp một phần lỗi: %s", e)
                ds = []
        theo_vec = False
        if not ds and theo_nghia is not None:
            try:   # chữ không ra: tìm theo NGHĨA ("khu căn hộ ven sông Thủ Thiêm" → vector tên + mô tả dự án đã nhúng sẵn `projects.nhung`)
                gan = [d for d in theo_nghia(ten) if d.get("khoa")]
                if gan:
                    ids = ",".join(urllib.parse.quote(str(d["khoa"])) for d in gan)
                    dong = self._get(f"projects?id=in.({ids})&select={self._COT_DU_AN_MUA}")
                    thu_tu = {str(d["khoa"]): i for i, d in enumerate(gan)}
                    ds = sorted((x for x in dong if isinstance(x, dict)), key=lambda x: thu_tu.get(str(x.get("id")), 9))
                    theo_vec = bool(ds)
            except Exception as e:  # noqa: BLE001 — vector là phần thêm; hỏng thì coi như kho chưa có
                log.warning("tra_du_an theo nghĩa lỗi: %s", e)
                ds = []
        ro = None if theo_vec else next((x for x in ds if cung_ten_du_an(ten, x.get("name"))), None)
        if ro:
            kq["khop"], kq["du_an"] = "ro", ro
        elif len(ds) == 1:
            kq["khop"], kq["du_an"] = "gan", ds[0]
        elif len(ds) >= 2:
            kq["khop"], kq["ung_vien"] = "nhieu", [x.get("name") for x in ds if x.get("name")]
            return kq
        else:
            return kq
        try:   # tài liệu dự án nối theo project_id — mới nhất, không nhớ: chủ dự án sửa là bot thấy ngay. Tài liệu một người bán gửi
            # (chưa admin xác nhận) cũng ra phía mua, gắn nhãn chưa chắc chắn (SRS-5.1zzzzzzz445; trước bị giấu tới khi duyệt, SRS-249).
            dong = self._get(f"du_an_kien_thuc?project_id=eq.{urllib.parse.quote(str(kq['du_an'].get('id') or ''))}&select=du_lieu&limit=1")
            docs = ((dong[0].get("du_lieu") or {}).get("docs") if dong else None) or []
            kq["kien_thuc"] = "\n\n".join(
                ("" if not d.get("nguoi_gui") or str(d["nguoi_gui"]).startswith("chac_chan:")
                 else '(Tài liệu chưa chắc chắn — một người gửi, nói kèm "em chưa xác minh")\n') + str(d.get("markdown") or "").strip()
                for d in docs if isinstance(d, dict) and d.get("markdown"))
        except Exception as e:  # noqa: BLE001 — còn dữ kiện `projects`, thiếu phần kiến thức
            log.warning("tra_du_an kiến thức lỗi: %s", e)
        return kq

    def du_an_goi_y(self, fields: dict[str, Any]) -> dict[str, Any] | None:
        """Dự án trong kho CÓ THỂ là nơi căn này nằm, để bot HỎI xác nhận một lần (SRS-5.1zzzzzzz181). Chat chị N. 20/10: "Khu nhà phố NYAL"
        ở 198 Trương Đình Hội — kho có "Ny'ah Phú Định" (58A Trương Đình Hội). Tên đã khớp (rõ hoặc gần giống + cùng đường) thì `_du_an`
        gắn thẳng, không hỏi. Còn lại cần đúng MỘT dự án trong kho cùng đường (cùng phường nếu cả hai biết) VÀ một trong hai (SRS-5.1zzzzzzz232,
        chủ dự án 28/10: "nhắc tới dự án hoặc chính xác địa chỉ dự án mới hỏi … còn trong 100m không hỏi"): khách CÓ nhắc một dự án (ô
        `du_an`), hoặc địa chỉ khách nêu trùng số nhà + đường với địa chỉ dự án trong kho. Chỉ cùng đường / ở gần thì không hỏi."""
        if self._du_an(fields):
            return None
        hop = self._du_an_cung_duong(fields)
        if len(hop) != 1:
            return None
        d = hop[0]
        if str(fields.get("du_an") or "").strip() or cung_dia_chi_du_an(fields.get("dia_chi"), fields.get("duong"), d.get("location_raw")):
            return d
        return None

    def _nho_tra(self, ten: str, chu: str, goi: Callable[[], Any]) -> Any:
        """Kết quả hàm tra CỐ ĐỊNH của DB (cùng chữ vào → cùng kết quả ra) nhớ trong bộ nhớ (SRS-5.1zzzzzzz92: mỗi lượt lưu 2–3 lần, mỗi
        lần gọi lại `chuan_dia_ban` + `boc_thong_so` với đúng chữ cũ — khâu ghi kho trung bình 2,8 s). Lỗi mạng không nhớ."""
        nho = self.__dict__.setdefault("_nho_ham", {})
        khoa = (ten, chu)
        if khoa not in nho:
            if len(nho) > 2000:
                nho.clear()
            nho[khoa] = goi()
        return nho[khoa]

    def _chuan_dia_ban(self, chu: str) -> tuple[str | None, str | None]:
        if not chu:
            return None, None
        try:
            kq = self._nho_tra("chuan_dia_ban", chu, lambda: self._request("POST", "rpc/chuan_dia_ban", data={"p_text": chu}))
        except Exception as e:
            log.warning("chuan_dia_ban lỗi: %s", e)
            return None, None
        dong = kq[0] if isinstance(kq, list) and kq else {}
        return dong.get("phuong"), dong.get("quan_cu")

    def _thong_so(self, fields: dict[str, Any], loai: str | None) -> dict[str, Any]:
        """Cột thông số (ngang · dài · tầng · phòng ngủ · WC · đường vào · hướng · nội thất …) đọc từ các ô AI đã bóc, qua cùng bộ đọc
        `boc_thong_so` của DB (SRS-5.1zzzzzzz65). Trước bản này chỉ `listing_facts` (bot TypeScript, đã gỡ) điền các cột đó → tin
        từ lõi Python lên web không có bảng thông số. Ô địa chỉ / giá / dự án không đưa vào (số nhà, "hẻm 123" không phải thông số);
        pháp lý đi đường riêng `ma_phap_ly` (mã AI đọc). Nhớ theo chữ đã gửi để không gọi lại mỗi lượt."""
        dong = []
        for k, v in fields.items():
            if k in _O_KHONG_PHAI_THONG_SO or str(k).startswith("_") or not isinstance(v, (str, int, float)) or not str(v).strip():
                continue
            nhan = NHAN_TRUNG_TINH[k] if k in NHAN_TRUNG_TINH else nhan_o_ngan(k)
            # Ô tính bằng MÉT mà AI ghi số trần ("20") → thêm "m" (SRS-5.1zzzzzzz100: bắn thử 21/10 "lộ giới đường: 20" — bộ đọc DB
            # chỉ nhận "20m", cột độ rộng đường vào bỏ trống). Đơn vị theo định nghĩa ô, không đoán.
            if k in _O_MET and re.fullmatch(r"\d+(?:[.,]\d+)?", str(v).strip()):
                v = f"{str(v).strip()}m"
            dong.append(f"{nhan}: {v}" if nhan else str(v))
        chu = "; ".join(dong)
        if not chu:
            return loi_vao_tu_o(fields, None)
        khoa = (loai or "", chu)
        if khoa not in self._thong_so_nho:
            try:
                kq = self._request("POST", "rpc/boc_thong_so", data={"p_text": chu, "p_type": loai})
            except Exception as e:  # noqa: BLE001 — thông số là phần thêm, tin vẫn lưu
                log.warning("boc_thong_so (thông số) lỗi: %s", e)
                return loi_vao_tu_o(fields, None)
            if len(self._thong_so_nho) > 2000:
                self._thong_so_nho.clear()
            self._thong_so_nho[khoa] = {c: kq[c] for c in COT_THONG_SO if isinstance(kq, dict) and kq.get(c) is not None}
        # `alley_width_m` là độ rộng ĐƯỜNG VÀO — hẻm, hoặc con đường với nhà mặt tiền (web in "Đường vào: Mặt tiền đường · đường
        # rộng 20 m"). Bản SRS-5.1zzzzzzz94 bỏ cột này với nhà mặt tiền là đọc sai nghĩa cột — gỡ ở SRS-5.1zzzzzzz95.
        # SRS-5.1zzzzzzz409: số kích thước AI đã bóc thắng bộ đọc chữ của DB.
        so_do = {c: so_met(fields.get(o)) for c, o in (("frontage_m", "mat_tien"), ("length_m", "dai_m"), ("rear_width_m", "hau_m"))}
        ra = {**cot_tu_o(fields), **self._thong_so_nho[khoa], **{c: v for c, v in so_do.items() if v}}
        return {**ra, **loi_vao_tu_o(fields, ra.get("access_type"))}

    def _patch(self, endpoint: str, data: dict) -> None:
        self._request("PATCH", endpoint, data=data, prefer="return=minimal")

    def _ghi_vai_nguoi_ban(self, seller_id: str, conv: Conversation) -> None:
        """SRS-5.1zzzzzzz530 (audit luồng rao bán 20/11, kịch bản C): khách nói "anh bên môi giới", lượt chat báo đúng 0,5% nhưng `sellers.seller_type`
        vẫn `ccrb` (mặc định lúc tạo, lõi không bao giờ cập nhật) — nạp lại hội thoại (mỗi lần lõi khởi động lại) đọc cột này thành chủ nhà:
        báo phí 1%, bản tin được ghi "Chính chủ", ghi_deal tính 1%. Vai đã rõ (AI đọc kèm cụm trích, `conv.user_type`) → ghi cột, nguồn `tu_nhan`;
        không ghi đè vai admin đặt tay. Nhớ trong bộ nhớ để không PATCH mỗi lượt."""
        vai = getattr(getattr(conv, "user_type", None), "value", None)
        # SRS-5.1zzzzzzz555 (audit chat Zalo P1-10): vai hạ về chưa rõ (người nhà nhờ bán) cũng ghi — bản trước khởi động lại thành "Chính chủ", phí 1%.
        ma = {"chu_nha": "ccrb", "moi_gioi": "nmg", "unknown": "unknown"}.get(str(vai or ""))
        if not ma:
            return
        nho = self.__dict__.setdefault("_vai_da_ghi", {})
        if nho.get(seller_id) == ma:
            return
        try:
            self._patch(f"sellers?id=eq.{seller_id}&or=(seller_type_source.is.null,seller_type_source.neq.admin)",
                        {"seller_type": ma, "seller_type_source": "suy_doan" if ma == "unknown" else "tu_nhan"})
            nho[seller_id] = ma
        except Exception as e:  # noqa: BLE001
            log.warning("Ghi vai người bán lỗi: %s", e)

    def _delete(self, endpoint: str) -> None:
        self._request("DELETE", endpoint, prefer="return=minimal")

    # --- Seller & Conversation Resolution --------------------------------

    def _get_or_create_seller(self, user_key: str, name: str | None = None) -> str | None:
        if user_key in self._seller_cache:
            return self._seller_cache[user_key]

        sellers = self._get(f"sellers?zalo_user_id=eq.{urllib.parse.quote(user_key)}")
        if sellers:
            seller_id = sellers[0]["id"]
            # SRS-5.1zzzzzzz276: cột `name` NULL (người bán tạo ngoài chat: bắn thử, CRM) → `.get("name", "")` trả None, `in None` ném
            # TypeError trước khi kịp nhớ cache → mọi tin của khách đó không xuống `messages`.
            ten_cu = sellers[0].get("name") or ""
            if name and ("Khách Zalo" in ten_cu or not ten_cu):
                try:
                    self._patch(f"sellers?id=eq.{seller_id}", {"name": name})
                except Exception as e:
                    log.warning("Failed to patch seller name: %s", e)
            self._seller_cache[user_key] = seller_id
            return seller_id

        # Create new seller row
        short_uid = user_key[-4:] if len(user_key) >= 4 else user_key
        display_name = name or f"Khách Zalo {short_uid}"
        try:
            res = self._post(
                "sellers",
                # SRS-5.1zzzzzzz530: chưa biết vai thì `unknown` (trước: `ccrb` — mọi người rao mới bị coi là chủ nhà khi nạp lại hội thoại).
                {"zalo_user_id": user_key, "name": display_name, "seller_type": "unknown", "seller_type_source": "suy_doan"}
            )
            if res:
                seller_id = res[0]["id"]
                self._seller_cache[user_key] = seller_id
                return seller_id
        except Exception as e:
            log.error("Failed to create seller in Supabase: %s", e)
            # 409: luồng khác (lưu nền / ghi token / xưng hô) vừa tạo CÙNG khách giữa lúc ta đọc và ghi — dòng đã có, đọc lại. Trả None ở
            # đây làm `_save` thoát sớm: tin của lượt đầu không xuống DB tới khi khách nhắn lượt sau (SRS-5.1zzzzzzz143).
            try:
                da_co = self._get(f"sellers?zalo_user_id=eq.{urllib.parse.quote(user_key)}")
            except Exception as e2:  # noqa: BLE001
                log.error("Đọc lại seller sau lỗi tạo cũng lỗi: %s", e2)
                da_co = []
            if da_co:
                self._seller_cache[user_key] = da_co[0]["id"]
                return da_co[0]["id"]
        return None

    def _id_ban_neu_co(self, user_key: str) -> str | None:
        """id dòng `sellers` của khách nếu đã có (KHÔNG tạo)."""
        sid = self._seller_cache.get(user_key)
        if sid:
            return sid
        rows = self._get(f"sellers?zalo_user_id=eq.{urllib.parse.quote(user_key)}&select=id")
        if rows:
            self._seller_cache[user_key] = rows[0]["id"]
            return rows[0]["id"]
        return None

    def _id_mua_neu_co(self, user_key: str) -> str | None:
        """id dòng `buyers` của khách nếu đã có (KHÔNG tạo)."""
        cache = self.__dict__.setdefault("_buyer_cache", {})
        bid = cache.get(user_key)
        if bid:
            return bid
        rows = self._get(f"buyers?zalo_user_id=eq.{urllib.parse.quote(user_key)}&select=id")
        if rows:
            cache[user_key] = rows[0]["id"]
            return rows[0]["id"]
        return None

    def _tim_hoi_thoai(self, seller_id: str | None, buyer_id: str | None) -> dict | None:
        """MỘT hội thoại cho mỗi khách Zalo (SRS-5.1zzzzzzz149): tìm theo `seller_id` HOẶC `buyer_id`, lấy cái bắt đầu sớm nhất."""
        dk = ([f"seller_id.eq.{seller_id}"] if seller_id else []) + ([f"buyer_id.eq.{buyer_id}"] if buyer_id else [])
        if not dk:
            return None
        rows = self._get(f"conversations?or=({','.join(dk)})&channel=eq.zalo_personal_test&select=id,seller_id,buyer_id"
                         "&order=started_at.asc&limit=1")
        return rows[0] if rows else None

    def _hoi_thoai_chung(self, user_key: str, ten: str | None = None, vai: str = "seller") -> str | None:
        """Hội thoại DUY NHẤT của khách Zalo, dù khách nói chuyện ở vai bán hay vai mua (SRS-5.1zzzzzzz149, chủ dự án 23/10: "1 zalo
        tính là 1 khách, 1 chỗ trong tin nhắn thôi, không tách ra"). Bản trước mỗi vai tự tạo hội thoại riêng (`seller_id` hoặc
        `buyer_id`) nên một người hiện hai dòng trên CRM và lịch sử mua / bán đứt nhau sau khi lõi khởi động lại. Nay: tìm theo
        cả hai id, gắn thêm id còn thiếu vào hội thoại đã có, chỉ tạo mới khi khách chưa có hội thoại nào. Vai bán tạo dòng
        `sellers`, vai mua tạo dòng `buyers`; dòng kia chỉ được gắn nếu ĐÃ có."""
        if vai == "buyer":
            bid = self.khach_mua(user_key, ten)
            if not bid:
                return None
            sid = self._id_ban_neu_co(user_key)
            khoa = f"mua:{bid}"
        else:
            sid = self._get_or_create_seller(user_key, ten)
            if not sid:
                return None
            bid = self._id_mua_neu_co(user_key)
            khoa = sid
        if khoa in self._conv_cache:
            return self._conv_cache[khoa]
        row = self._tim_hoi_thoai(sid, bid)
        if row:
            va = {k: v for k, v in (("seller_id", sid), ("buyer_id", bid)) if v and not row.get(k)}
            if va:
                self._patch(f"conversations?id=eq.{row['id']}", va)
            conv_id = row["id"]
        else:
            body: dict[str, Any] = {"channel": "zalo_personal_test", "started_at": datetime.now(timezone.utc).isoformat()}
            if sid:
                body["seller_id"] = sid
            if bid:
                body["buyer_id"] = bid
            try:
                tao = self._post("conversations", body)
            except Exception as e:  # noqa: BLE001
                # SRS-5.1zzzzzzz230: chỉ mục duy nhất `conversations_buyer_uniq` / `_seller_uniq` — luồng lưu nền và luồng báo cần người cùng
                # tạo hội thoại cho khách mới, luồng thua bị từ chối. Hội thoại đã có thì đọc lại, đừng trả None (cờ cần người không bật).
                lai = self._tim_hoi_thoai(sid, bid)
                if not lai:
                    log.error("Failed to create conversation in Supabase: %s", e)
                    return None
                tao = [lai]
            conv_id = tao[0]["id"] if tao else None
            if not conv_id:
                return None
        if sid:
            self._conv_cache[sid] = conv_id
        if bid:
            self._conv_cache[f"mua:{bid}"] = conv_id
        return conv_id

    def _ghi_so_loi(self, nguon: str, chi_tiet: str) -> None:
        """Một dòng sổ lỗi qua `log_loi` (DB che SĐT). Không bao giờ ném — ghi sổ hỏng thì chỉ còn journal."""
        try:
            self._request("POST", "rpc/log_loi", data={"p_source": nguon, "p_detail": chi_tiet[:500]})
        except Exception as e:  # noqa: BLE001
            log.warning("log_loi lỗi: %s", e)

    def ghi_luot_chat(self, user_key: str, incoming_text: str, bot_reply: str, zalo_msg_id: str | None = None,
                      role: str = "seller", user_name: str | None = None, nhan_luc: str | None = None, nguoi_gui: str = "bot",
                      ghi_chu: str = "") -> None:
        """Một lượt chat → hai dòng `messages` (khách, bot) + đẩy hội thoại lên đầu CRM. Dùng chung đường tìm / tạo người bán và
        hội thoại với `save` (SRS-5.1zzzzzzz56 — trước đây supabase_sync có bản riêng). Lượt MUA ghi vào hội thoại mua.
        20/10/2026 (SRS-5.1zzzzzzz84): hội thoại trong cache có thể đã bị xoá ở chỗ khác — khách gõ "hello" (reset ở bản kho của
        engine, không phải bản này), admin xoá khách, bắn thử dọn. Chèn tin vào hội thoại đã xoá → 409 (khoá ngoại) → mọi tin của
        khách đó rơi im tới lần khởi động lại (DB: hội thoại thật 0 tin trong khi last_message_at vẫn chạy). Gặp 409 thì bỏ cache,
        tìm / tạo lại hội thoại, ghi lại một lần."""
        if not (self.is_configured and user_key):
            return
        try:
            self._ghi_luot_chat_mot_lan(user_key, incoming_text, bot_reply, zalo_msg_id, role, user_name, nhan_luc, nguoi_gui, ghi_chu)
        except urllib.error.HTTPError as e:
            if e.code != 409:
                raise
            self._seller_cache.pop(user_key, None)
            self._conv_cache.clear()
            self._ghi_luot_chat_mot_lan(user_key, incoming_text, bot_reply, zalo_msg_id, role, user_name, nhan_luc, nguoi_gui, ghi_chu)

    def _ghi_luot_chat_mot_lan(self, user_key: str, incoming_text: str, bot_reply: str, zalo_msg_id: str | None,
                               role: str, user_name: str | None, nhan_luc: str | None, nguoi_gui: str = "bot",
                               ghi_chu: str = "") -> None:
        conv_id = self._hoi_thoai_chung(user_key, user_name, "buyer" if role == "buyer" else "seller")
        if not conv_id:
            return
        now_iso = datetime.now(timezone.utc).isoformat()
        if incoming_text:
            # 20/10/2026 (SRS-5.1zzzzzzz82): giờ tin khách là lúc lõi NHẬN tin (`nhan_luc`), không phải lúc bot trả lời xong — hai
            # dòng cùng giờ thì CRM không đo được bot trả lời mất bao lâu.
            msg = {"conversation_id": conv_id, "sender": "seller" if role == "seller" else "buyer",
                   "body": incoming_text, "created_at": nhan_luc or now_iso}
            if zalo_msg_id:
                msg["zalo_msg_id"] = str(zalo_msg_id)
            # SRS-5.1zzzzzzz365 (sổ lỗi 21/10–01/11: "ghi tin vào messages hỏng: HTTP Error 409: Conflict" 34 lần): `zalo_msg_id` là khoá duy
            # nhất — cùng một tin tới hai lần (bridge thử lại khi mạng nghẽn; khách thả cảm xúc nhiều lần lên CÙNG một tin, msg_id
            # `react-<luồng>-<tin>`) → 409 → `ghi_luot_chat` tưởng hội thoại đã xoá, ghi lại vẫn 409 rồi ném: dòng LỜI BOT của lượt đó mất khỏi
            # CRM. Trùng khoá là đúng thiết kế (một tin Zalo một dòng) → bỏ qua dòng trùng, vẫn ghi lời bot.
            self._post("messages?on_conflict=zalo_msg_id" if zalo_msg_id else "messages", msg,
                       prefer="resolution=ignore-duplicates,return=minimal" if zalo_msg_id else "return=minimal")
        if bot_reply:
            # `nguoi_gui` = "human" khi câu là của admin (gõ tay trên acc clone / ô gửi ở /admin/tin-nhan) — CRM tô màu riêng (SRS-216).
            dong = {"conversation_id": conv_id, "sender": nguoi_gui if nguoi_gui in ("bot", "human") else "bot",
                    "body": bot_reply, "created_at": now_iso}
            if ghi_chu:   # tin phụ $$$$$ của lượt — chỉ CRM hiện, bot không đọc lại (SRS-5.1zzzzzzz473)
                dong["ghi_chu_test"] = ghi_chu
            self._post("messages", dong, prefer="return=minimal")
        self._patch(f"conversations?id=eq.{conv_id}", {"last_message_at": now_iso})

    def danh_dau_nguoi_that(self, user_key: str, role: str = "seller") -> bool:
        """Người thật vừa nói trong hội thoại (admin gõ tay trên acc clone → bridge `human_note`, hoặc gửi từ /admin/tin-nhan) →
        `conversations.human_touch_at` để CRM hiện "người thật đã vào" (SRS-5.1zzzzzzz216). Không đụng `human_hold` (nút giữ)."""
        if not (self.is_configured and user_key):
            return False
        conv_id = self._hoi_thoai_chung(user_key, None, "buyer" if role == "buyer" else "seller")
        if not conv_id:
            return False
        self._patch(f"conversations?id=eq.{conv_id}", {"human_touch_at": datetime.now(timezone.utc).isoformat()})
        return True

    def dang_giu_hoi_thoai(self, user_key: str) -> bool:
        """Admin đang GIỮ hội thoại (`conversations.human_hold`, nút "giữ" trên /admin/tin-nhan → `giu_khach`) → bot im
        (SRS-5.1zzzzzzz82). Trước đó lõi không đọc cờ này: admin nhắn tay, bot vẫn trả lời chồng. Lỗi đọc → coi như không giữ
        (bot vẫn trả lời, không bỏ khách) và ghi log."""
        if not (self.is_configured and user_key):
            return False
        uk = urllib.parse.quote(user_key)
        try:
            for vai, fk in (("sellers", "conversations_seller_id_fkey"), ("buyers", "conversations_buyer_id_fkey")):
                if self._get(f"conversations?select=human_hold,{vai}!{fk}!inner(zalo_user_id)"
                             f"&{vai}.zalo_user_id=eq.{uk}&human_hold=is.true&limit=1"):
                    return True
        except Exception as e:  # noqa: BLE001
            log.warning("Đọc human_hold lỗi: %s", e)
        return False

    def trang_thai_zalo(self, user_key: str) -> tuple[str, float]:
        """(số Zalo khách nhắn tới, người thật đang nói tới lúc nào) — hai ô chỉ SQLite giữ (SRS-5.1zzzzzzz560). Không có / lỗi → ("", 0)."""
        try:
            cu = self.fallback.load(user_key) if self.fallback else None
        except Exception as e:  # noqa: BLE001
            log.warning("trang_thai_zalo: đọc SQLite lỗi (%s)", type(e).__name__)
            cu = None
        return (cu.so_nhan or "", cu.nhuong_san_den or 0.0) if cu else ("", 0.0)

    def _xep_tin_admin(self, row: dict, user_key: str | None = None) -> bool:
        """MỘT cửa cho mọi tin nội bộ nhắn admin (`reminders` kind "escalation", bridge kéo qua escalation-feed) từ lõi — SRS-5.1zzzzzzz321
        (bắn thử ban-thu-mua 02/11: lịch xem của "Khách thử" nhắn tới admin thật). ID thử (`la_id_thu`, cùng danh sách với DB) thì không xếp.
        Thiếu `user_key` mà có `buyer_id` thì tra Zalo ID của người mua. Trả True khi đã xếp."""
        if not user_key and row.get("buyer_id"):
            r = self._get(f"buyers?id=eq.{row['buyer_id']}&select=zalo_user_id&limit=1")
            user_key = (r[0].get("zalo_user_id") if r else None) or None
        if user_key and self._request("POST", "rpc/la_id_thu", data={"p": user_key}) is True:
            return False
        self._post("reminders", {"kind": "escalation", "status": "pending", **row}, prefer="return=minimal")
        return True

    def bao_can_nguoi(self, user_key: str, trich: str, ten: str | None = None, role: str = "seller", them: str = "") -> bool:
        """Khách xin gặp người thật (SRS-5.1zzzzzzz82): bật `needs_human` (khung "khách cần người thật" trên /admin) và xếp một tin
        nội bộ "🙋" vào `reminders` — bridge kéo qua escalation-feed rồi nhắn Zalo cho admin (tin nội bộ không bao giờ tới
        chủ nhà, `laTinNoiBo`). ID thử (`la_id_thu`) chỉ bật cờ, không nhắn admin. Trả True khi đã xếp tin / bật cờ."""
        if not (self.is_configured and user_key):
            return False
        # Một hội thoại chung cho cả hai vai (SRS-5.1zzzzzzz149) — trigger conversations_email_upset còn gửi email admin.
        seller_id = None if role == "buyer" else self._get_or_create_seller(user_key, ten)
        conv_id = self._hoi_thoai_chung(user_key, ten, "buyer" if role == "buyer" else "seller")
        if not conv_id:
            return False
        now_iso = datetime.now(timezone.utc).isoformat()
        self._patch(f"conversations?id=eq.{conv_id}", {"needs_human": True, "needs_human_at": now_iso})
        vai = "người mua" if role == "buyer" else "người bán"
        loi = che_so_ca_nhan(str(trich or ""), thay="[số]")[:160]   # không đẩy SĐT khách vào tin nội bộ
        self._xep_tin_admin({
            "due_at": now_iso, "seller_id": seller_id, "buyer_id": self.khach_mua(user_key, ten) if role == "buyer" else None,
            "note": f"🙋 Khách cần người thật — {ten or 'khách Zalo'} ({vai}): “{loi}”.{them} Mở /admin/tin-nhan để nhận khách.",
        }, user_key)
        return True

    def cau_mau_tu_kho(self) -> dict[str, str]:
        """Câu mẫu cố định chủ dự án sửa ở CRM (bảng `cau_mau`, SRS-5.1zzzzzzz106) — khoá → câu. Lỗi đọc thì ném lên (cau_mau
        giữ bản lần trước / mặc định)."""
        if not self.is_configured:
            return {}
        return {r["khoa"]: r["cau"] for r in self._get("cau_mau?select=khoa,cau") if r.get("khoa") and r.get("cau")}

    def phap_ly_tu_kho(self) -> dict[str, dict]:
        """Kho kiến thức pháp lý admin sửa trên DB (bảng `kien_thuc_phap_ly`, SRS-5.1zzzzzzz176) — khoá → {tra_loi, cap_nhat}."""
        if not self.is_configured:
            return {}
        return {r["khoa"]: {"tra_loi": r.get("tra_loi"), "cap_nhat": str(r.get("cap_nhat") or "")}
                for r in self._get("kien_thuc_phap_ly?select=khoa,tra_loi,cap_nhat") if r.get("khoa")}

    # --- Khách chấm sao cho AI (SRS-5.1zzzzzzz104) --------------------------

    def da_xin_danh_gia(self, user_key: str) -> bool:
        """Khách đã được xin chấm sao chưa (một dòng mỗi khách ở `danh_gia_ai`). ID thử (`la_id_thu`) luôn False — bắn thử lần nào
        cũng thấy câu xin. Đọc kho lỗi thì ném lên — engine coi như không xin (không làm phiền khách vì lỗi kho)."""
        if not (self.is_configured and user_key):
            return True
        if self._request("POST", "rpc/la_id_thu", data={"p": user_key}) is True:
            return False
        return bool(self._get(f"danh_gia_ai?select=id&zalo_user_id=eq.{urllib.parse.quote(user_key)}&limit=1"))

    def tinh_hinh_tin(self, conv: Conversation) -> dict[str, int] | None:
        """Đếm THẬT cho tin đang nói (SRS-5.1zzzzzzz116 — chủ nhà hỏi "có ai hỏi mua chưa"): khách bấm quan tâm (`interests`), câu
        hỏi của khách mua (`info_requests`), lịch hẹn xem chưa huỷ (`viewings`). Chỉ con số, không danh tính khách mua."""
        li = getattr(conv, "active", None)
        if not (self.is_configured and li is not None and la_uuid(li.listing_id)):
            return None
        lid = str(uuid.UUID(li.listing_id))
        dem = lambda bang, them="": len(self._get(f"{bang}?listing_id=eq.{lid}{them}&select=listing_id&limit=500"))  # noqa: E731
        a, b, c = cung_luc(lambda: dem("interests"), lambda: dem("info_requests"), lambda: dem("viewings", "&status=neq.cancelled"))
        return {"quan_tam": a, "hoi": b, "hen_xem": c}

    @staticmethod
    def _tin_goc_cua(conv: Conversation, li: Any) -> str:
        """Tin nhắn nguyên văn người bán thuộc ĐÚNG căn này: từ `history_start` của căn tới chỗ căn kế bắt đầu (SRS-5.1zzzzzzz142)."""
        lich_su = getattr(conv, "history", None) or []
        bd = max(0, int(getattr(li, "history_start", 0) or 0))
        sau = [int(getattr(x, "history_start", 0) or 0) for x in conv.listings if int(getattr(x, "history_start", 0) or 0) > bd]
        return gom_tin_goc(lich_su, bd, min(sau) if sau else len(lich_su))

    def _ghi_noi_bo(self, lid: str, rieng: dict[str, Any], tin_goc: str = "") -> None:
        """Ô riêng của chủ + tin nhắn gốc → `listing_noi_bo` (SRS-5.1zzzzzzz116, 142). Không lưu SĐT (che như `ghi_danh_gia`). Lỗi chỉ ghi log —
        tin vẫn lưu, ô vẫn còn trong phiên (SQLite trên máy 146 giữ bản đầy đủ). `tin_goc` tính lại từ lịch sử mỗi lần nên ghi đè cả cột `du_lieu`
        là an toàn; nó đã che SĐT và có trần riêng (không bị cắt 500 chữ như ô riêng)."""
        du_lieu: dict[str, Any] = {k: che_so_ca_nhan(str(v), thay="[số]")[:500] for k, v in rieng.items()}
        # SRS-5.1zzzzzzz438: nhãn ô đi cùng dữ liệu (`_nhan`, từ FIELD_LABELS) — trang admin hiện đúng các ô lõi đã ghi, không giữ danh sách riêng
        # (bản trước admin viết cứng 4 ô, 7 ô lõi ghi thêm — cọc, đồng ý ký bán, sổ gốc, ngày ra sổ / hoàn công — nằm trong DB mà không ai thấy).
        nhan = {k: nhan_o_ngan(k) for k in du_lieu if not k.startswith("_") and k in FIELD_LABELS}
        if nhan:
            du_lieu["_nhan"] = nhan
        if tin_goc:
            du_lieu["tin_goc"] = tin_goc
        try:
            self._post("listing_noi_bo?on_conflict=listing_id", {
                "listing_id": lid, "du_lieu": du_lieu, "updated_at": datetime.now(timezone.utc).isoformat(),
            }, prefer="resolution=merge-duplicates,return=minimal")
        except Exception as e:  # noqa: BLE001
            log.warning("ghi listing_noi_bo lỗi: %s", e)

    def _doc_noi_bo(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        """listing id → ô riêng đã lưu (SRS-5.1zzzzzzz116). Lỗi → {} (bot hỏi lại cụm đó cùng lắm một lần)."""
        if not ids:
            return {}
        try:
            dong = self._get(f"listing_noi_bo?listing_id=in.({','.join(ids)})&select=listing_id,du_lieu")
        except Exception as e:  # noqa: BLE001
            log.warning("đọc listing_noi_bo lỗi: %s", e)
            return {}
        return {str(d.get("listing_id")): {k: v for k, v in (d.get("du_lieu") or {}).items() if k in O_NOI_BO} for d in dong}   # bỏ `_nhan`, `tin_goc`

    def ghi_xin_danh_gia(self, user_key: str, role: str = "seller", ten: str | None = None) -> bool:
        """Ghi lúc xin chấm sao. Dòng đã có (ID thử bắn lại) thì làm mới: điểm cũ xoá, giờ xin mới."""
        if not (self.is_configured and user_key):
            return False
        now_iso = datetime.now(timezone.utc).isoformat()
        self._post("danh_gia_ai?on_conflict=zalo_user_id", {
            "zalo_user_id": user_key, "vai": "mua" if role == "buyer" else "ban", "ten_khach": (ten or None),
            "hoi_luc": now_iso, "sao": None, "loi_khach": None, "tra_loi_luc": None, "da_bao_admin": False,
        }, prefer="resolution=merge-duplicates,return=minimal")
        return True

    def ghi_danh_gia(self, user_key: str, sao: int, trich: str, ten: str | None = None, role: str = "seller") -> bool:
        """Ghi điểm khách chấm. ≤ 2 sao → xếp tin nội bộ "⭐" vào `reminders` (bridge kéo qua escalation-feed nhắn admin, như
        `bao_can_nguoi`); ID thử chỉ ghi điểm, không nhắn admin."""
        if not (self.is_configured and user_key and 1 <= int(sao) <= 5):
            return False
        now_iso = datetime.now(timezone.utc).isoformat()
        loi = che_so_ca_nhan(str(trich or ""), thay="[số]")[:300]   # không lưu SĐT khách
        vai = "mua" if role == "buyer" else "ban"
        bao = False
        if int(sao) <= 2:   # tin nội bộ qua MỘT cửa `_xep_tin_admin` (ID thử không nhắn admin)
            seller_id = None if role == "buyer" else self._get_or_create_seller(user_key, ten)
            bao = self._xep_tin_admin({
                "due_at": now_iso, "seller_id": seller_id, "buyer_id": self.khach_mua(user_key, ten) if role == "buyer" else None,
                "note": f"⭐ Khách chấm {int(sao)} sao cho AI — {ten or 'khách Zalo'} "
                        f"({'người mua' if role == 'buyer' else 'người bán'}): “{loi[:160]}”. Xem /admin/danh-gia, mở /admin/tin-nhan để hỗ trợ.",
            }, user_key)
        self._post("danh_gia_ai?on_conflict=zalo_user_id", {
            "zalo_user_id": user_key, "vai": vai, "ten_khach": (ten or None), "sao": int(sao), "loi_khach": loi,
            "tra_loi_luc": now_iso, "da_bao_admin": bool(bao),
        }, prefer="resolution=merge-duplicates,return=minimal")
        return True

    # --- ConversationStore Protocol --------------------------------------

    def _hang_luu(self, user_key: str) -> "queue.Queue":
        """Mỗi khách MỘT hàng đợi lưu + một luồng xử lý — giữ đúng thứ tự (khoá trần không bảo đảm vào trước ra trước: bản chụp cũ có
        thể ghi SAU bản mới, đè dữ liệu mới)."""
        with self.__dict__.setdefault("_khoa_tao_luu", threading.Lock()):
            hang = self.__dict__.setdefault("_hang_luu_khach", {})
            if user_key not in hang:
                q: queue.Queue = queue.Queue()

                def chay() -> None:
                    while True:
                        chup = q.get()
                        try:
                            self._save(chup)
                        except Exception as e:  # noqa: BLE001 — _save đã tự ghi sổ lỗi; luồng không được chết
                            log.error("Lưu nền lỗi: %s", e)
                        finally:
                            q.task_done()
                threading.Thread(target=chay, daemon=True, name=f"luu-{user_key[-4:]}").start()
                hang[user_key] = q
            return hang[user_key]

    def luu_nen(self, conv: Conversation) -> None:
        """Lần lưu CUỐI mỗi lượt chạy nền (SRS-5.1zzzzzzz92): bot gửi lời ngay, không chờ 5+ lần gọi Supabase. Lưu một BẢN CHỤP của
        hội thoại (lượt sau có thể đang sửa conv), theo hàng đợi của khách."""
        try:
            chup = copy.deepcopy(conv)
        except Exception as e:  # noqa: BLE001 — không chụp được thì lưu ngay như cũ, lượt trả lời không được hỏng vì việc lưu
            log.warning("Không chụp được hội thoại để lưu nền (%s) — lưu ngay", type(e).__name__)
            self.save(conv)
            return
        chup._goc = conv   # SRS-5.1zzzzzzz559: trạng thái đọc từ DB phải về phiên thật, không chỉ bản chụp
        self._hang_luu(conv.user_key).put(chup)

    def save(self, conv: Conversation) -> None:
        """Lưu ngay — chờ hàng lưu nền của khách xong trước, để lượt sau (`_trang_thai_web` lưu rồi đọc trạng thái) không bị bản chụp
        cũ ghi đè sau đó."""
        hang = self.__dict__.get("_hang_luu_khach", {}).get(conv.user_key)
        if hang is not None:
            hang.join()
        self._save(conv)

    def _save(self, conv: Conversation, lan_hai: bool = False) -> None:
        """Persist conversation, listings, and leads into Supabase."""
        # Always mirror into local fallback first if configured for backup/safety
        if self.fallback:
            try:
                self.fallback.save(conv)
            except Exception as e:
                log.warning("Fallback SQLite save failed: %s", e)

        if not self.is_configured:
            return
        self.ghi_deal_con_treo()   # SRS-5.1zzzzzzz542 (audit ECC P1-9): dòng deals lần trước ghi hụt → thử lại

        # SRS-5.1zzzzzzz149: khách đang ở vai MUA không có tin rao — không tạo dòng `sellers` + hội thoại bán rỗng cho họ (đó là chỗ
        # một người bị tách làm hai trên CRM). Hội thoại và tin nhắn của họ ghi ở `ghi_luot_chat` (cùng một hội thoại chung).
        if getattr(conv, "role", None) == "buyer":
            return
        try:
            seller_id = self._get_or_create_seller(conv.user_key)
            if not seller_id:
                return

            conv_id = self._hoi_thoai_chung(conv.user_key, None, "seller")
            now_iso = datetime.now(timezone.utc).isoformat()

            # 1. Update conversation timestamp
            if conv_id:
                self._patch(f"conversations?id=eq.{conv_id}", {"last_message_at": now_iso})
            self._ghi_vai_nguoi_ban(seller_id, conv)

            # 2. Persist listings into Supabase `listings` table
            lid_dang_noi = None
            # Khách MUA không có tin rao: căn mồi rỗng Listing() mọi hội thoại mở ra không được thành một dòng `listings`
            # (bắn thử 19/10, SRS-5.1zzzzzzz71). Việc của khách mua ghi qua KhoNguoiMua.
            def ghi_can(li: Any) -> None:
                nonlocal lid_dang_noi
                # Ô riêng của chủ (SRS-5.1zzzzzzz116: lý do bán, người đứng tên, giờ xem, chìa khoá) không vào `boc_tach` — cột đó
                # đọc công khai qua API với tin đang bán — mà vào bảng `listing_noi_bo` (chỉ admin) sau khi có id tin.
                fields = {k: v for k, v in li.prop.fields.items() if k not in O_NOI_BO and k != "_ma_tin"}
                rieng = {k: li.prop.fields[k] for k in sorted(O_NOI_BO) if li.prop.fields.get(k)}
                # 20/10/2026 (SRS-5.1zzzzzzz83): enum `listing_deal` là ban / cho_thue — bản trước ghi "thue" → 22P02, cả dòng tin
                # cho thuê không bao giờ xuống DB (không lên web, không có trên /admin), lỗi chỉ nằm ở journal.
                deal_type = "cho_thue" if li.prop.is_rental else "ban"
                listing_payload: dict[str, Any] = {
                    "seller_id": seller_id,
                    "code": _ma_tin(li),
                    "deal": deal_type,
                    "street": fields.get("duong"),
                    # OPEN-59 (SRS-5.1zzzzzzz241): tin cùng căn ở loại giao dịch kia — liên kết mềm, không khoá ngoại.
                    **({"cung_can_id": str(uuid.UUID(fields["_cung_can"]))} if la_uuid(str(fields.get("_cung_can") or "")) else {}),
                    # Ô khách lờ 2 lần (để sau bản nháp) đi kèm tin dưới khoá nội bộ `_hoan` — lõi khởi động lại (mỗi lần khởi động lại lõi)
                    # không quên rồi hỏi lại từ đầu (SRS-5.1zzzzzzz90). Khoá `_` không ra khách (`fields_khach`, `_thong_so`).
                    # `_thong_so_ai` (SRS-5.1zzzzzzz94): thông số / loại BĐS do lõi AI quyết — hai trigger đoán bằng regex trên mô tả
                    # (`listings_boc_thong_so`, `listings_fill_property_type`, 20261002a) đứng ngoài. Bắn thử KB5 21/10: mô tả bản nháp
                    # "lộ giới 20m" bị regex đọc lại thành `alley_width_m` = 20 trên căn mặt tiền, đè chỗ lõi để trống.
                    # `_diem_boa` (SRS-5.1zzzzzzz520): điểm chất lượng bốn mảng BOA tính lại mỗi lần ghi — `diem_tin` trên DB đọc.
                    "boc_tach": {**{k: v for k, v in fields.items() if k != KHOA_LUU},
                                 **({"_hoan": sorted(li.prop.hoan)} if getattr(li.prop, "hoan", None) else {}),
                                 **({KHOA_LUU: diem} if (diem := chuoi_luu(li)) else {}), "_thong_so_ai": True},
                    "updated_at": now_iso,
                }
                if fields.get("dia_chi"):
                    listing_payload["location_raw"] = fields["dia_chi"]
                phuong, quan, nguon_phuong = self._dia_ban(fields)
                if phuong:
                    listing_payload["ward"] = phuong
                    listing_payload["ward_source"] = nguon_phuong
                du_an = self._du_an(fields)
                if du_an and du_an.get("id"):
                    listing_payload["project_id"] = du_an["id"]
                    # Mã căn người bán nói (ô `ma_so_can`) là dữ liệu RIÊNG của tin, nối với kho chung bằng project_id (SRS-5.1zzzzzzz249,
                    # chủ dự án 28/10: "mã căn thì người bán sẽ cung cấp, ghi vào dữ liệu listing riêng"). Trước bản này cột luôn trống.
                    ma = str(fields.get("ma_so_can") or "").strip()
                    if ma:
                        listing_payload["unit_code"] = ma[:40]
                if quan:
                    listing_payload["district"] = quan
                listing_payload.update(self._thong_so(fields, ma_loai_db(li.prop.loai_hinh)))
                ma_pl = ma_phap_ly(fields)
                if ma_pl:
                    listing_payload["legal_status"] = ma_pl
                hc = hoan_cong_theo_ai(fields)
                if hc is not None:
                    listing_payload["has_completion"] = hc
                dt = so_m2(fields, li.prop.is_rental)
                if dt is not None:
                    listing_payload["area_m2"] = dt
                if fields.get("gia"):
                    listing_payload["price_raw"] = str(fields["gia"])
                    listing_payload["price_source"] = "chu_xac_nhan"   # ô giá chỉ ghi khi có bằng chứng trong lời khách (SRS-5.1zzzzzzz73)
                if ma_loai_db(li.prop.loai_hinh):
                    listing_payload["property_type"] = ma_loai_db(li.prop.loai_hinh)

                # Tin trên DB mang ĐÚNG id của Listing (uuid) — thư mục ảnh trên Storage là `<uuid>/…` và ràng buộc
                # listing_media_duong_dan_theo_uuid đòi khớp (SRS-5.1zzzzzzz56). Tin cũ tạo trước bản này: tìm theo code.
                lid_mong = str(uuid.UUID(li.listing_id)) if la_uuid(li.listing_id) else None
                cot_doc = "id,status,price_source,ward_source,property_type_source,deal,area_m2,boc_tach"
                existing = self._get(f"listings?id=eq.{lid_mong}&select={cot_doc}") if lid_mong else []
                if not existing:
                    existing = self._get(f"listings?seller_id=eq.{seller_id}&code=eq.{listing_payload['code']}&select={cot_doc}")
                # Căn ngoài vùng nhận tin (SRS-5.1zzzzzzz86): đã có dòng (tạo lượt trước, khi chưa biết tỉnh) thì ẩn; chưa có thì
                # không tạo — trigger đăng tin không đụng tới `an`.
                ngoai_vung = bool(fields.get("_ngoai_vung"))
                # SRS-5.1zzzzzzz177: dòng `listings` chỉ tạo khi khách đã cho ÍT NHẤT một ô thật (loại / địa chỉ / giá…) — lời chào không đẻ
                # tin rỗng `cho_thong_tin` (23/10: 4 dòng rỗng `chua_ro` của 4 người chỉ chào, kể cả khách mua). Dòng đã có thì vẫn cập nhật.
                co_o_that = bool(li.prop.loai_hinh) or any(v for k, v in fields.items() if not k.startswith("_"))
                if not existing and not co_o_that:
                    return
                if existing:
                    lid = existing[0]["id"]
                    # Admin đã sửa tay ô nào trên CRM (nguồn = admin, SRS-5.1zzzzzzz89) thì lượt chat sau KHÔNG ghi đè ô đó — trước
                    # đây phường / giá admin sửa bị lượt chat kế tiếp ghi lại theo bản lõi.
                    for nguon, cots in (("price_source", ("price_raw", "price_source")), ("ward_source", ("ward", "ward_source")),
                                        ("property_type_source", ("property_type",))):
                        if existing[0].get(nguon) in ("admin", "admin_xac_minh"):   # admin_xac_minh: OPEN-31, SRS-5.1zzzzzzz241
                            for c in cots:
                                listing_payload.pop(c, None)
                    # SRS-5.1zzzzzzz559: diện tích khách không đổi so với lần ghi trước thì giữ cột (admin có thể đã sửa tay)
                    if existing[0].get("area_m2") and dt == so_m2(existing[0].get("boc_tach") or {}, existing[0].get("deal") == "cho_thue"):
                        listing_payload.pop("area_m2", None)
                    # SRS-5.1zzzzzzz559: chỉ ghi trạng thái khi khách vừa đổi; không thì lấy trạng thái DB về phiên (admin ẩn / chốt không bị lật)
                    ma = "an" if ngoai_vung else ma_trang_thai(li.doi_trang_thai, existing[0].get("status")) if li.doi_trang_thai else None
                    if ma:
                        listing_payload["status"] = ma
                    doi = li.doi_trang_thai
                    self._patch(f"listings?id=eq.{lid}", listing_payload)
                    trang_thai_ve_phien(conv, li, doi, ma or existing[0].get("status"))
                    gia_chot = (li.prop.fields.get("gia_chot") or "").strip()   # SRS-5.1zzzzzzz456: giá chốt chủ báo trong chat
                    if ma == "da_chot":   # chốt kèo → dòng deals (SRS-5.1zzzzzzz70); báo khách quan tâm do trigger DB lo
                        # SRS-5.1zzzzzzz542 (audit ECC P1-9): căn thuê tính 0,75 tháng tiền thuê, không lấy tỷ lệ bán theo vai.
                        vai = getattr(conv, "vai_phi", None) or getattr(conv, "user_type", None)
                        self.ghi_deal(lid, ti_le_phi_chot(vai, bool(li.prop.is_rental)), gia_chot)
                    elif gia_chot and existing[0].get("status") == "da_chot":
                        self.cap_nhat_gia_chot(lid, gia_chot)
                elif ngoai_vung:
                    return
                else:
                    # Tin tạo từ chat chỉ lên web khi khách đồng ý bản nháp (trigger listings_quyet_dinh_dang_tin đọc
                    # can_chu_duyet + chu_duyet_at; SRS-5.1zzzzzzz47). Admin / Excel tạo tin thì cờ này false như cũ.
                    # source: cột mặc định 'import_excel' → mọi tin chat bị gắn nhãn nhập Excel (SRS-5.1zzzzzzz83).
                    moi = {**listing_payload, "status": "cho_thong_tin", "can_chu_duyet": True, "source": "chat_zalo"}
                    if lid_mong:
                        moi["id"] = lid_mong
                    tao = self._post("listings", moi)
                    lid = (tao[0].get("id") if tao else None) or lid_mong
                if lid:
                    self._ghi_anh(lid, getattr(li, "media", None) or [])
                    tin_goc = self._tin_goc_cua(conv, li)
                    if rieng or tin_goc:
                        self._ghi_noi_bo(lid, rieng, tin_goc)
                    if li.listing_id == getattr(conv, "active_listing_id", None):
                        lid_dang_noi = lid

            # SRS-5.1zzzzzzz561: mỗi căn một try — bản trước căn đầu lỗi là mọi căn sau không xuống DB.
            for li in ([] if getattr(conv, "role", None) == "buyer" else conv.listings):
                try:
                    ghi_can(li)
                except Exception as e:  # noqa: BLE001
                    if not lan_hai and isinstance(e, urllib.error.HTTPError) and e.code == 409:
                        raise
                    log.error("Ghi căn %s lỗi: %s", li.listing_id[:8], e)
                    self._ghi_so_loi("supabase save", f"căn {li.listing_id[:8]}: {type(e).__name__}: {e}")

            # 3. Căn đang nói tới → sellers.active_listing_id, để khởi động lại (mỗi lần khởi động lại lõi) không quay về căn đầu tiên.
            if lid_dang_noi and self._active_da_ghi.get(seller_id) != lid_dang_noi:
                self._patch(f"sellers?id=eq.{seller_id}", {"active_listing_id": lid_dang_noi})
                self._active_da_ghi[seller_id] = lid_dang_noi

        except Exception as e:
            if not lan_hai and isinstance(e, urllib.error.HTTPError) and e.code == 409:
                # SRS-5.1zzzzzzz561: id người bán / hội thoại trong cache đã bị xoá ở chỗ khác (CRM, "hello" ở bản kho kia) → khoá ngoại 409 mãi
                # tới lúc khởi động lại. Bỏ cache, tìm / tạo lại, ghi lại một lần — như `ghi_luot_chat` (SRS-5.1zzzzzzz84).
                self._seller_cache.pop(conv.user_key, None)
                self._conv_cache.clear()
                return self._save(conv, lan_hai=True)
            log.error("Failed to save conversation to Supabase: %s", e)
            # SRS-5.1zzzzzzz83: ghi hỏng mà chỉ có journal là im lặng (tin cho thuê mất suốt mà không ai thấy) → sổ lỗi.
            self._ghi_so_loi("supabase save", f"{type(e).__name__}: {e}")

    def _ghi_anh(self, lid: str, media: list[dict]) -> None:
        """Ảnh / giấy tờ đã lên Supabase Storage (`kho_anh.SupabaseMediaStore`) → dòng `listing_media` để web hiện ảnh (bucket
        công khai) và admin xem giấy tờ (bucket riêng). Chỉ ghi tệp nằm đúng thư mục `<uuid tin>/`; trùng (bucket, khoá) thì bỏ qua."""
        dong = []
        for i, m in enumerate(media or []):
            bucket, _, khoa = str(m.get("path") or "").partition("/")
            if bucket not in (BUCKET_CONG_KHAI, BUCKET_RIENG) or not khoa.startswith(f"{lid}/"):
                continue
            if f"{bucket}/{khoa}" in self._anh_da_ghi:
                continue
            mime = m.get("content_type") or ("image/jpeg" if re.search(r"\.jpe?g$", khoa, re.I) else
                                              "application/pdf" if khoa.lower().endswith(".pdf") else "application/octet-stream")
            b_nho, _, k_nho = str(m.get("ban_nho") or "").partition("/")   # OPEN-38: bản nhỏ 480px cùng bucket, cùng thư mục tin
            dong.append({"listing_id": lid, "bucket": bucket, "storage_path": khoa, "mime_type": mime,
                         "media_type": "giay_to" if bucket == BUCKET_RIENG else "khac",
                         "sort_order": min(i, 9999), "nguon": "chat",
                         "variants": {"480": k_nho} if b_nho == bucket and k_nho.startswith(f"{lid}/") else {}})
        if not dong:
            return
        try:
            self._request("POST", "listing_media?on_conflict=bucket,storage_path", data=dong,
                          prefer="resolution=ignore-duplicates,return=minimal")
            self._anh_da_ghi.update(f"{d['bucket']}/{d['storage_path']}" for d in dong)
        except Exception as e:  # noqa: BLE001 — ghi ảnh hỏng thì tin vẫn lưu, lượt sau thử lại
            log.warning("ghi listing_media lỗi: %s", e)

    def ghi_duyet(self, conv: Conversation, dong_y: bool, can: Any = None) -> None:
        """Khách ĐỒNG Ý bản nháp → `chu_duyet_at` = bây giờ (trigger cho lên web nếu đủ giá / diện tích / phường); KHÔNG đồng ý →
        xoá dấu (tin đang hiển thị thì trigger hạ về `cho_thong_tin`). Quyết định đồng ý hay không là của lượt AI, đã kiểm trích
        dẫn ở engine (SRS-5.1zzzzzzz47). `can` = căn khách duyệt (engine chốt lúc quyết duyệt, SRS-5.1zzzzzzz544); thiếu thì căn đang nói."""
        if not self.is_configured:
            return
        sid = self._get_or_create_seller(conv.user_key)
        if not sid:
            return
        code = _ma_tin(can or conv.active)
        self._patch(f"listings?seller_id=eq.{sid}&code=eq.{code}",
                    {"chu_duyet_at": datetime.now(timezone.utc).isoformat() if dong_y else None})

    def ghi_ban_tin(self, conv: Conversation, mo_ta: str, can: Any = None) -> None:
        """Thân bản tin khách vừa duyệt → `listings.description` (web hiện qua sanitizeDescription — lọc SĐT, FR-104). Ghi đúng chữ
        khách đã thấy, không viết lại (SRS-5.1zzzzzzz89). `can` như `ghi_duyet`."""
        if not self.is_configured or not (mo_ta or "").strip():
            return
        sid = self._get_or_create_seller(conv.user_key)
        if not sid:
            return
        code = _ma_tin(can or conv.active)
        self._patch(f"listings?seller_id=eq.{sid}&code=eq.{code}", {"description": mo_ta.strip()})

    # Cột → ô bot hỏi: đúng ba điều kiện của `listing_du_dang_tin` (giá · diện tích · phường).
    _COT_DANG_TIN = (("phuong", "ward"), ("dien_tich", "area_m2"), ("gia", "price_vnd"))

    _TEN_HANG = {"vang": "Vàng", "bac": "Bạc", "dong": "Đồng"}

    def noi_moi_gioi(self, ma: str, user_key: str) -> dict | None:
        """Nối đăng ký môi giới đã duyệt với Zalo đang nhắn bằng mã kích hoạt (rpc `noi_moi_gioi`, SRS-5.1zzzzzzz524).
        {"ok": True, "ma_moi_gioi", "ho_ten"} hoặc {"ok": False, "loi"}; kho không cấu hình / lỗi mạng → None."""
        if not self.is_configured or not ma or not user_key:
            return None
        try:
            d = self._request("POST", "rpc/noi_moi_gioi", data={"p_ma": ma, "p_zalo": user_key})
        except Exception as e:  # noqa: BLE001
            log.warning("noi_moi_gioi lỗi: %s", type(e).__name__)
            return None
        if isinstance(d, dict) and d.get("ok"):
            self.__dict__.setdefault("_hang_nho", {}).pop(user_key, None)   # hạng / loại người rao vừa đổi
        return d if isinstance(d, dict) else None

    def noi_khach_gioi_thieu(self, user_key: str, ma: str | None = None, sdt: str | None = None) -> dict | None:
        """Khách do môi giới giới thiệu (rpc `noi_khach_gioi_thieu`, SRS-5.1zzzzzzz527): tìm hồ sơ theo mã khách (KH-…), số điện thoại, hoặc
        Zalo đã nối từ trước; khớp thì hồ sơ ghi Zalo này + một dòng nhật ký. {"ok": True, "moi", "ma_khach", "ma_moi_gioi", "ten_moi_gioi"}
        hoặc {"ok": False, "loi"}; kho không cấu hình / lỗi mạng → None."""
        if not self.is_configured or not user_key:
            return None
        try:
            d = self._request("POST", "rpc/noi_khach_gioi_thieu", data={"p_zalo": user_key, "p_ma": ma, "p_sdt": sdt})
        except Exception as e:  # noqa: BLE001
            log.warning("noi_khach_gioi_thieu lỗi: %s", type(e).__name__)
            return None
        return d if isinstance(d, dict) else None

    def hang_nguoi_ban(self, user_key: str, moi: bool = False) -> str | None:
        """Hạng người rao theo DB (`diem_nguoi_ban` → `hang_theo_diem`) — MỘT nguồn với trigger gắn nhãn "cần kiểm chứng thêm"
        (SRS-5.1zzzzzzz466 / 472). Chưa có dòng người bán → "Đồng" (0 căn). Không tạo người bán. Nhớ 30 giây (`moi` = đọc lại);
        lỗi → None (engine dùng số `gamification`)."""
        if not self.is_configured or not user_key:
            return None
        nho = self.__dict__.setdefault("_hang_nho", {})
        if not moi and user_key in nho and time.time() - nho[user_key][0] < 30:
            return nho[user_key][1]
        try:
            sid = self._seller_cache.get(user_key)
            if not sid:
                r = self._get(f"sellers?zalo_user_id=eq.{urllib.parse.quote(user_key)}&select=id&limit=1")
                sid = r[0]["id"] if r else None
            hang = "Đồng"
            if sid:
                d = self._request("POST", "rpc/diem_nguoi_ban", data={"p_seller_id": sid}) or {}
                diem = d.get("diem") if isinstance(d, dict) else None
                if isinstance(diem, (int, float)):
                    hang = "Vàng" if diem >= 80 else "Bạc" if diem >= 50 else "Đồng"
        except Exception as e:  # noqa: BLE001
            log.warning("hang_nguoi_ban lỗi: %s", e)
            return None
        if len(nho) > 500:
            nho.clear()
        nho[user_key] = (time.time(), hang)
        return hang

    def duoc_nhap_bang_tinh(self, user_key: str) -> bool:
        """SRS-5.1zzzzzzz544 (audit ECC chat Zalo P1-5): nhập rổ hàng từ bảng tính (một dòng một tin) chỉ cho admin (bảng `admins`) hoặc môi
        giới đã được duyệt (`sellers.ma_moi_gioi`). Lỗi mạng → False (không mở cửa nhập hàng loạt khi không kiểm được)."""
        if not self.is_configured or not user_key:
            return False
        la_nv = getattr(self, "la_nhan_vien", None)
        if la_nv is not None and la_nv(user_key):
            return True
        try:
            return bool(self._get(f"sellers?zalo_user_id=eq.{urllib.parse.quote(user_key)}&ma_moi_gioi=not.is.null&select=id&limit=1"))
        except Exception as e:  # noqa: BLE001
            log.warning("duoc_nhap_bang_tinh lỗi: %s", type(e).__name__)
            return False

    def trang_thai_tin(self, conv: Conversation) -> dict | None:
        """Tin đang nói có ĐANG HIỂN THỊ trên web không — đọc `status` thật (trigger `listings_quyet_dinh_dang_tin` quyết),
        không suy từ điểm đủ của lõi (SRS-5.1zzzzzzz44). {"len_web", "thieu": [ô], "cho_duyet", "can_kiem_chung"}; lỗi / chưa có dòng → None."""
        if not self.is_configured:
            return None
        try:
            sid = self._get_or_create_seller(conv.user_key)
            if not sid:
                return None
            code = _ma_tin(conv.active)
            rows = self._get(f"listings?seller_id=eq.{sid}&code=eq.{code}"
                             "&select=status,ward,area_m2,price_vnd,can_chu_duyet,chu_duyet_at,can_kiem_chung")
        except Exception as e:  # noqa: BLE001 — không biết thì bot nói trung tính, không bịa "đã đăng"
            log.warning("trang_thai_tin lỗi: %s", e)
            return None
        if not rows:
            return None
        r = rows[0]
        thieu = [o for o, cot in self._COT_DANG_TIN if r.get(cot) in (None, "")]
        # SRS-5.1zzzzzzz259: "đang hiển thị" = cùng bộ trạng thái web hiện (`_DB_DANG_HIEN`), không chỉ `dang_ban` — tin khách mua vừa quan tâm
        # (`dang_quan_tam`) bị coi là chưa lên web, bot hỏi chủ nhà duyệt lại tin đang bán.
        return {"len_web": r.get("status") in _DB_DANG_HIEN, "thieu": thieu, "ma": code,   # mã → link trang tin (SRS-5.1zzzzzzz220)
                "da_go": {"an": "đang ẩn", "da_chot": "đã chốt giao dịch"}.get(r.get("status")),   # SRS-5.1zzzzzzz559
                "cho_duyet": not thieu and bool(r.get("can_chu_duyet")) and not r.get("chu_duyet_at"),
                # SRS-5.1zzzzzzz466: căn thứ 6 trở đi của người rao hạng Đồng — hiển thị kèm nhãn "cần kiểm chứng thêm" (SRD §IV.3)
                "can_kiem_chung": bool(r.get("can_kiem_chung"))}

    def hen_bao_len_web(self, conv: Conversation) -> bool:
        """Tin chủ nhà đã duyệt mà chưa hiển thị (hệ thống / admin đang hoàn tất) → một nhắc `len_web`: `gui_nhac` chờ tới khi tin `dang_ban`
        rồi nhắn chủ nhà kèm link (SRS-5.1zzzzzzz254, chủ dự án 28/10: "nhắn khi tin hiển thị … cấu hình hệ thống để làm đi"). Đã có nhắc
        đang chờ của tin này thì thôi. True khi có nhắc (mới hoặc sẵn)."""
        if not self.is_configured:
            return False
        try:
            sid = self._get_or_create_seller(conv.user_key)
            code = _ma_tin(conv.active)
            tin = self._get(f"listings?seller_id=eq.{sid}&code=eq.{code}&select=id") if sid else []
            if not tin:
                return False
            if self._get(f"reminders?kind=eq.len_web&status=eq.pending&listing_id=eq.{tin[0]['id']}&select=id"):
                return True
            from datetime import datetime, timezone
            self._post("reminders", {"kind": "len_web", "seller_id": sid, "listing_id": tin[0]["id"],
                                     "due_at": datetime.now(timezone.utc).isoformat(), "note": f"báo chủ nhà khi tin #{code} hiển thị"},
                       prefer="return=minimal")
            return True
        except Exception as e:  # noqa: BLE001 — hẹn hụt thì bot không hứa nhắn (prompt đọc cờ)
            log.warning("hen_bao_len_web lỗi: %s", e)
            return False

    def xac_nhan_con_ban(self, conv: Conversation) -> int:
        """Chủ nhà đáp "còn" tin hỏi còn bán (SRS-5.1zzzzzzz295, `hoi_con_ban`): ghi `xac_nhan_con_ban_at` = bây giờ cho các căn của người bán
        này vừa được hỏi (nhắc `con_ban` đã gửi trong 7 ngày) mà vẫn đang hiển thị. Trả số căn đã ghi; lỗi / không có tin hỏi → 0."""
        if not self.is_configured:
            return 0
        try:
            from datetime import datetime, timedelta, timezone
            bay_gio = datetime.now(timezone.utc)
            sid = self._get_or_create_seller(conv.user_key)
            if not sid:
                return 0
            tu = urllib.parse.quote((bay_gio - timedelta(days=7)).isoformat(), safe="")
            hoi = self._get(f"reminders?kind=eq.con_ban&status=eq.sent&seller_id=eq.{sid}&sent_at=gte.{tu}&select=listing_id")
            ids = sorted({str(r["listing_id"]) for r in hoi if r.get("listing_id")})
            if not ids:
                return 0
            self._patch(f"listings?id=in.({','.join(ids)})&status=in.(dang_ban,dang_quan_tam)", {"xac_nhan_con_ban_at": bay_gio.isoformat()})
            return len(ids)
        except Exception as e:  # noqa: BLE001 — ghi hụt thì 20 ngày sau hỏi lại, không vỡ lượt chat
            log.warning("xac_nhan_con_ban lỗi: %s", e)
            return 0

    @staticmethod
    def _nguoi_noi_cuoi(rows: list[dict]) -> str | None:
        """Vai của khách ở tin KHÁCH gần nhất trong hội thoại chung (`messages.sender` = buyer / seller) — để nạp lại phiên đúng phía."""
        return next((m.get("sender") for m in reversed(rows) if m.get("sender") in ("buyer", "seller")), None)

    @staticmethod
    def _tin_that(row: dict) -> bool:
        """Dòng `listings` có nội dung thật (khác ô nháp rỗng tạo ở lượt chào: loại `chua_ro`, không diện tích / giá, `boc_tach` chỉ có dấu nội bộ)."""
        bt = row.get("boc_tach") or {}
        return bool(row.get("area_m2") or row.get("price_vnd") or row.get("property_type") not in (None, "chua_ro")
                    or any(k not in ("_thong_so_ai", "_hoan") for k in bt))

    @staticmethod
    def _lich_su(rows: list[dict]) -> list:
        from .engine import Turn
        ra = []
        for m in rows:
            ts = 0.0
            if m.get("created_at"):
                try:
                    ts = datetime.fromisoformat(m["created_at"].replace("Z", "+00:00")).timestamp()
                except Exception:  # noqa: BLE001
                    pass
            # SRS-5.1zzzzzzz555 (audit chat Zalo P1-13): lời admin / CTV gõ tay là lời phía mình — bản trước nạp lại thành lời KHÁCH (lọt vào bằng chứng ô tin).
            vai = "assistant" if m.get("sender", "") in ("bot", "assistant", "human", "ctv") else "user"
            ra.append(Turn(role=vai, content=m.get("body", ""), at=ts))
        return ra

    def _phien_mua(self, user_key: str) -> list:
        """Lịch sử hội thoại MUA của khách (chỉ ĐỌC, không tạo); rỗng nếu khách không có dòng `buyers` / hội thoại mua / tin nào."""
        bs = self._get(f"buyers?zalo_user_id=eq.{urllib.parse.quote(user_key)}&select=id")
        if not bs:
            return []
        hoi = self._tim_hoi_thoai(None, bs[0]["id"])
        if not hoi:
            return []
        return self._lich_su(self._tin_gan_nhat(hoi["id"]))

    def _tin_gan_nhat(self, conv_id: str) -> list[dict]:
        """SRS-5.1zzzzzzz561: PostgREST trả tối đa 1.000 dòng — xếp tăng dần thì hội thoại dài chỉ nạp được đoạn CŨ. Lấy đoạn mới nhất rồi đảo lại."""
        return self._get(f"messages?conversation_id=eq.{conv_id}&order=created_at.desc,seq.desc&limit={LICH_SU_TOI_DA}")[::-1]

    def _conv_tu_phien_mua(self, user_key: str, mua: list) -> Any:
        """Hội thoại của khách chỉ đi mua: lịch sử từ Supabase, hồ sơ nhu cầu / xưng hô / chế độ test từ SQLite (Supabase không có cột đó)."""
        from .engine import Conversation, Listing
        from .schema import BuyerLead
        cu = None
        if self.fallback:
            try:
                cu = self.fallback.load(user_key)
            except Exception as e:  # noqa: BLE001
                log.warning("Fallback SQLite load failed: %s", e)
        conv = Conversation(user_key=user_key, assistant=assign_assistant(user_key), history=mua,
                            listings=[Listing(prop=Property())], role="buyer")
        conv.buyer_lead = (cu.buyer_lead if cu and cu.buyer_lead is not None else None) or BuyerLead(user_key=user_key)
        if cu:
            conv.nhu_cau_khac = cu.nhu_cau_khac   # SRS-5.1zzzzzzz286: các bộ nhu cầu đã cất — chỉ SQLite giữ phía lõi
            conv.price_book = cu.price_book
            conv.last_ai_at = cu.last_ai_at
            conv.xung_ho = cu.xung_ho
            conv.xung_ho_goi_y = cu.xung_ho_goi_y   # SRS-5.1zzzzzzz440: gợi ý theo hồ sơ Zalo — chỉ SQLite
            conv.so_nhan = cu.so_nhan   # SRS-5.1zzzzzzz210: số Zalo khách nhắn tới — Supabase không có cột này
            conv.so_vai = cu.so_vai   # vai đặt trên số nào (SRS-5.1zzzzzzz331) — chỉ SQLite
            conv.nhuong_san_den = cu.nhuong_san_den   # SRS-5.1zzzzzzz216: người thật đang nói tới lúc nào — chỉ SQLite
        return conv

    def load(self, user_key: str) -> Any:
        """Load conversation from Supabase.
        CRITICAL: If the seller or conversation was deleted on CRM (aioinhadat.vercel.app),
        this returns None so the bot immediately resets its session!
        """
        from .engine import Conversation, Listing

        if not self.is_configured:
            return self.fallback.load(user_key) if self.fallback else None

        try:
            # 1. Check if seller exists in Supabase
            sellers = self._get(f"sellers?zalo_user_id=eq.{urllib.parse.quote(user_key)}")
            if not sellers:
                # SRS-5.1zzzzzzz147: khách chỉ đi MUA không có dòng `sellers` nhưng có hội thoại mua — nạp lại, đừng coi là người mới.
                mua = self._phien_mua(user_key)
                if mua:
                    return self._conv_tu_phien_mua(user_key, mua)
                # User was deleted on CRM! Drop any cache and return None (reset bot session)
                self._seller_cache.pop(user_key, None)
                if self.fallback:
                    self.fallback.reset(user_key)
                return None

            seller = sellers[0]
            seller_id = seller["id"]
            self._seller_cache[user_key] = seller_id

            # 2. Check if conversation exists
            bid = self._id_mua_neu_co(user_key)
            hoi = self._tim_hoi_thoai(seller_id, bid)   # MỘT hội thoại chung cho cả vai bán và vai mua (SRS-5.1zzzzzzz149)
            conv_id = None
            if not hoi:
                # Hội thoại bị xoá / reset trên CRM: bỏ lịch sử. 19/10/2026 (SRS-5.1zzzzzzz77): người bán vẫn có tin trên DB (tin
                # nhập từ CRM, rổ hàng, hội thoại đã xoá) thì vẫn nạp tin — bản trước trả None, lõi coi như người mới: chủ nhà trả
                # lời câu khách mua hỏi xong bị hỏi "căn này là chung cư, nhà phố hay đất" và sinh thêm một tin rỗng.
                if self.fallback:
                    self.fallback.reset(user_key)
                if not self._get(f"listings?seller_id=eq.{seller_id}&select=id&limit=1"):
                    return None
            else:
                conv_id = hoi["id"]
                self._conv_cache[seller_id] = conv_id
                if bid:
                    self._conv_cache[f"mua:{bid}"] = conv_id

            # Bản SQLite trên máy 146 giữ thứ Supabase không có cột (bảng giá riêng, mốc lịch sử, ảnh đã cất, đã trình bản nháp…) —
            # Supabase vẫn là nguồn cho tin và hội thoại, SQLite chỉ bù phần thiếu (SRS-5.1zzzzzzz63).
            cu = None
            if self.fallback:
                try:
                    cu = self.fallback.load(user_key)
                except Exception as e:  # noqa: BLE001
                    log.warning("Fallback SQLite load failed: %s", e)

            # 3. Load listings for this seller
            db_listings = self._get(f"listings?seller_id=eq.{seller_id}&order=created_at.asc")
            noi_bo = self._doc_noi_bo([str(r["id"]) for r in db_listings if r.get("id")])
            listings: list[Listing] = []
            for row in db_listings:
                boc_tach = dict(row.get("boc_tach") or {})
                hoan = boc_tach.pop("_hoan", None)
                boc_tach.pop("_thong_so_ai", None)   # dấu cho DB, không phải ô tin
                boc_tach.update(noi_bo.get(str(row.get("id")), {}))
                loai = loai_tu_db(row.get("property_type"), boc_tach)
                boc_tach = {**o_tu_cot(row, loai), **boc_tach}   # SRS-5.1zzzzzzz257: tin tạo ngoài chat — ô lấy từ cột khi boc_tach trống
                prop = Property(
                    loai_hinh=loai,
                    is_rental=(row.get("deal") in ("cho_thue", "thue")),
                    fields=boc_tach,
                )
                if isinstance(hoan, list):
                    prop.hoan = {str(x) for x in hoan}
                # listing_id = uuid của dòng (bỏ gạch) khi tin tạo từ bản 19/10 (code = 8 ký tự đầu id) — để ảnh ghi đúng thư
                # mục `<uuid>/` và lượt sau cập nhật đúng dòng; tin cũ giữ code như trước (SRS-5.1zzzzzzz56).
                # SRS-5.1zzzzzzz268: tin tạo ngoài chat (CRM, rổ mẫu) mã khác 8 ký tự đầu id — trước đây id căn = mã tin (không phải uuid) nên ảnh chủ
                # nhà gửi vào thư mục cũ, `_ghi_anh` bỏ, không lên web (bắn thử ban-thu-kiem F). Nay id căn luôn là uuid, mã riêng giữ ở `_ma_tin`.
                rid = str(row.get("id") or "").replace("-", "")
                ma_db = str(row.get("code") or "")
                lid_engine = rid or ma_db
                boc_tach.pop("_ma_tin", None)
                if rid and ma_db and ma_db.upper() != rid[:8].upper():
                    boc_tach["_ma_tin"] = ma_db
                cu_li = next((x for x in (cu.listings if cu else []) if x.listing_id == lid_engine), None)
                li = Listing(
                    listing_id=lid_engine,
                    prop=prop,
                    # Đã trình bản nháp chưa: bản SQLite trên máy 146 nhớ đúng; không có thì suy từ DB (khách đã duyệt, hoặc tin đã đủ ý —
                    # bản nháp đi ngay lượt đủ ý). Trước đây so với "dang_rao" (không có trên DB) nên luôn sai → trình lại bản nháp.
                    # SRS-5.1zzzzzzz257: tin ĐÃ hiển thị / đang giao dịch (tạo ngoài chat, chưa có bản SQLite) cũng coi là đã trình — chủ nhà trả
                    # lời câu khách mua xong không bị gửi lại "📋 Em sẽ rao như vầy" cho tin đang bán.
                    listing_proposed=cu_li.listing_proposed if cu_li else bool(
                        row.get("chu_duyet_at") or prop.summary_ready() or row.get("status") in ("dang_ban", "dang_quan_tam", "da_coc", "da_chot")),
                    status=trang_thai_tu_db(row.get("status"), prop.is_rental),
                    history_start=cu_li.history_start if cu_li else 0,
                    media=cu_li.media if cu_li else [],
                )
                listings.append(li)

            # 4. Load messages for history
            history_rows = self._tin_gan_nhat(conv_id) if conv_id else []
            history = self._lich_su(history_rows)
            if cu and len(history_rows) >= LICH_SU_TOI_DA:   # phần đầu bị cắt → mốc bắt đầu của từng căn lùi theo
                lech = max(0, len(cu.history) - len(history))
                for li in listings:
                    li.history_start = max(0, li.history_start - lech)

            # 5. Reconstruct Conversation
            ids = [li.listing_id for li in listings]
            active = str(seller.get("active_listing_id") or "").replace("-", "")
            if active not in ids:
                active = cu.active_listing_id if cu and cu.active_listing_id in ids else (ids[-1] if ids else None)
            conv = Conversation(
                user_key=user_key,
                user_type=vai_tu_seller_type(seller.get("seller_type")),
                assistant=assign_assistant(user_key),
                history=history,
                listings=listings if listings else [Listing(prop=Property())],
                active_listing_id=active,
                # SRS-5.1zzzzzzz147: dòng tin RỖNG (ô nháp tạo ở lượt chào) không làm khách thành người bán — bản trước
                # `if listings` nên sau khi lõi khởi động lại khách đang đi mua bị nạp thành người bán.
                # SRS-5.1zzzzzzz153: khách vừa mua vừa bán — vai theo TIN KHÁCH GẦN NHẤT (messages.sender). Bản trước thấy có tin bán thật là
                # "seller" mãi, nên người từng rao bán rồi quay lại đi mua luôn bị nạp thành người bán sau mỗi lần lõi khởi động lại.
                role=(self._nguoi_noi_cuoi(history_rows)
                      or ("seller" if any(self._tin_that(r) for r in db_listings) else (cu.role if cu else "unknown"))),
            )
            if cu:
                conv.price_book = cu.price_book
                conv.buyer_lead = cu.buyer_lead
                conv.nhu_cau_khac = cu.nhu_cau_khac   # SRS-5.1zzzzzzz286
                conv.last_ai_at = cu.last_ai_at
                conv.xung_ho = cu.xung_ho   # khách tự xưng gì (SRS-5.1zzzzzzz76) — Supabase không có cột này
                conv.xung_ho_goi_y = cu.xung_ho_goi_y   # gợi ý theo hồ sơ Zalo (SRS-5.1zzzzzzz440) — chỉ SQLite
                conv.so_nhan = cu.so_nhan   # số Zalo khách nhắn tới (SRS-5.1zzzzzzz210) — Supabase không có cột này
                conv.so_vai = cu.so_vai   # vai đặt trên số nào (SRS-5.1zzzzzzz331) — chỉ SQLite
                conv.nhuong_san_den = cu.nhuong_san_den   # người thật đang nói tới lúc nào (SRS-5.1zzzzzzz216) — chỉ SQLite
                if conv.user_type.value == "unknown":
                    conv.user_type = cu.user_type
            if conv.role == "buyer" and conv.buyer_lead is None:
                from .schema import BuyerLead
                conv.buyer_lead = BuyerLead(user_key=user_key)
            return conv

        except Exception as e:
            log.error("Failed to load conversation from Supabase: %s. Using fallback.", e)
            return self.fallback.load(user_key) if self.fallback else None

    def reset(self, user_key: str) -> None:
        """Reset conversation and listings for this user directly in Supabase."""
        self._seller_cache.pop(user_key, None)
        self.__dict__.setdefault("_buyer_cache", {}).pop(user_key, None)
        if self.fallback:
            try:
                self.fallback.reset(user_key)
            except Exception as e:
                log.warning("Fallback SQLite reset failed: %s", e)

        if not self.is_configured:
            return

        try:
            sellers = self._get(f"sellers?zalo_user_id=eq.{urllib.parse.quote(user_key)}")
            seller_id = sellers[0]["id"] if sellers else None
            # SRS-5.1zzzzzzz189 (chủ dự án 26/10: "reset để chat lại mà nhu cầu mua vẫn lưu"): bản trước thoát ngay khi không có dòng
            # `sellers` và không bao giờ đụng `buyers` — hồ sơ nhu cầu (`preferences`) sống sót qua `$$$$$` nên vòng báo căn mới vẫn bắn.
            buyer_id = self._id_mua_neu_co(user_key)
            if not seller_id and not buyer_id:
                return

            # 0. Hồ sơ người mua: xoá nhu cầu, căn quan tâm, sổ tin báo căn mới (giữ dòng `buyers` — lịch hẹn / yêu cầu thông tin trỏ vào nó)
            if buyer_id:
                self._delete(f"interests?buyer_id=eq.{buyer_id}")
                self._delete(f"reminders?kind=eq.match&buyer_id=eq.{buyer_id}")
                self._delete(f"buyer_needs?buyer_id=eq.{buyer_id}")   # SRS-5.1zzzzzzz286: các bộ nhu cầu
                self._patch(f"buyers?id=eq.{buyer_id}", {"preferences": {}, "bao_can_moi": True})

            # 1. Delete or unlist listings
            if seller_id:
                self._delete(f"listings?seller_id=eq.{seller_id}")

            # 2. Delete conversations and messages
            dk = ([f"seller_id.eq.{seller_id}"] if seller_id else []) + ([f"buyer_id.eq.{buyer_id}"] if buyer_id else [])
            convs = self._get(f"conversations?or=({','.join(dk)})&select=id")   # hội thoại chung gắn cả seller_id và buyer_id (SRS-149)
            for c in convs:
                cid = c["id"]
                self._delete(f"messages?conversation_id=eq.{cid}")
                self._delete(f"conversations?id=eq.{cid}")

            # 3. Clear cache
            if seller_id:
                self._conv_cache.pop(seller_id, None)
            for k in [k for k in self._conv_cache if k.startswith("mua:")]:   # khoá phía mua cũng trỏ vào hội thoại vừa xoá
                self._conv_cache.pop(k, None)
            log.info("Successfully reset user %s in Supabase", user_key)
        except Exception as e:
            log.error("Failed to reset user %s in Supabase: %s", user_key, e)
