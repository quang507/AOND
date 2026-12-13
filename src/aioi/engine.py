"""Conversation engine — orchestrates the chat brain.

Per turn it: (1) silently extracts property data from the user's message into the
dynamic schema, (2) recomputes gamification scores, (3) picks the next single field to
ask about, and (4) generates a <=30-word persona reply. State is kept in-memory per
conversation (persisted to Supabase via SupabaseConversationStore).
"""
from __future__ import annotations

import contextvars
import difflib
import hashlib
import html as _html
import json
import logging
import re
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import unicodedata
from typing import Any
from urllib.parse import urlparse
from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from uuid import uuid4

from . import gamification as g
from . import phap_ly
from .prompts import _dien_tich_mo_ho, khoi_nhan_vat, nhan_o_ngan, viec_phieu, viec_theo_khoi
from .prompts import NHAN_VIEC_LUOT, khoi_doi_so, khoi_so_dang_nhan
from .prompts import CHINH_SACH_PHI, KHOI_MOT_UU_TIEN, LOC_KHACH, NHAN_DUONG_VAO, SU_THAT_CAN, khoi_kich_hoat_mg, khoi_loc_khach, khoi_su_that_can, TIEN_ICH_GAN, YEU_CAU_VIET_TOI_DA
from . import cau_mau
from . import so_token
from .sdt import che_giay_to, che_sdt
from . import che_do_test
from .delivery import _is_formatted_post, tach_ban_tin
from .prompts import _MO_DAU_RE   # dòng mở bản nháp "(📋) Em/Mình sẽ rao như vầy nhé…:" (SRS-5.1zzzzzzz132)
from .danh_gia import KHOI_SAP_XIN_SAO, cau_xin_sao, doc_sao, khoi_cam_on_sao, vua_xin_sao
from . import du_an_mua
from .anh_can import da_gui_het
from .assistants import Assistant, assign_assistant
from .drive import extract_drive_id
from .fetch import (
    FetchedMedia,
    TRINH_DUYET,
    FetchError,
    fetch_media,
    fetch_raw,
    is_drive_folder,
)
from .llm import LLMProvider, Message
from .llm.base import RANH_GIOI_CACHE, TRONG_LUOT_CHAT
from .web import SITE_HOST
from . import so_sanh
from . import bulk
from . import inventory as inv
from .viec_luot import TrangThaiLuot, Viec, viec_luot
from .projects import (
    InMemoryProjectStore,
    Project,
    ProjectStore,
    UnitType,
    dong_ke_thua,
    la_chac_chan,
    la_ma_phieu,
    ma_phieu,
    merge_facts,
    normalize_project_name,
)
from .prompts import (
    nhan_o,
    EXTRACTION_SYSTEM,
    OPERATIONS_SYSTEM,
    OPERATIONS_SYSTEM_BAN,
    OPERATIONS_SYSTEM_MUA,
    PROJECT_EXTRACTION_SYSTEM,
    UNIT_TYPE_EXTRACTION_SYSTEM,
    build_buyer_chat_system,
    khoi_tin_tra_loi,
    lean_system_prompt_cho_luot,
    SOAT_O_HOI_SYSTEM,
    soat_o_hoi_schema,
    build_column_map_system,
    NHAN_CHUA_CHAC,
    build_project_docs_block,
    build_transcribe_instruction,
    build_fee_followup_system,
    _fee_hint,
    khoi_bao_phi,
    muc_phi,
    khoi_hoi_coc,
    khoi_hoi_phap_ly,
    khoi_hoi_sau_dang,
    khoi_xin_them_anh,
    khoi_kha_nang_ban,
    khoi_tinh_hinh_ban,
    khoi_dinh_gia,
    khoi_hoi_ve_mua,
    khoi_trang_thai_web,
    TAI_LIEU_CHUNG_SYSTEM,
    tai_lieu_chung_schema,
    DANH_SACH_LO_SYSTEM,
    danh_sach_lo_schema,
    SOAT_BINH_GIA_SYSTEM,
    soat_binh_gia_schema,
    build_greeting,
    khoi_chao_lan_dau,
    khoi_chao_tu_van,
    build_listing_proposal_system,
    build_ngoai_vung_system,
    khoi_hoi_mat_tien,
    khoi_so_lech,
    so_lieu_lech,
    trong_vung_nhan_tin,
    khoi_xin_dang,
    khoi_diem_tin,
    khoi_cau_chuan,
    cat_truoc_mo_dau,
    build_inventory_instruction,
    build_media_group_instruction,
    build_media_read_instruction,
    build_project_block,
    DEED_VISION_INSTRUCTION,
    FIELD_LABELS,
    deed_extraction_schema,
    column_map_schema,
    extraction_schema,
    inventory_schema,
    inventory_scope_schema,
    media_group_schema,
    operations_schema,
    operations_schema_ban,
    operations_schema_mua,
    INVENTORY_SCOPE_SYSTEM,
    project_extraction_schema,
    unit_type_extraction_schema,
)
from .imaging import downscale_image
from .revenue import SellerRole
from .schema import ANH_TIN_DEP, CAU_MO_MUA, CUM_XIN_ANH, FACETS, HOUSE_TYPES, KHOA_PHAP_LY, loai_phap_ly, O_COC, O_GIA_CHOT, O_HE_THONG_TRA, O_NOI_BO, O_SAU_DANG, O_TU_VAN_MUA, Property, BuyerLead, PropertyGroup, _so_nguyen
from .prompts import Y_MO_DAU
from .dia_danh import TraDiaDanh, bo_dau, bo_so_nha, khoi_dia_danh, phuong_kho_hem, ten_tran
from .xung_ho import goi_toi as goi_toi_khach, tre as _xung_tre
# SRS-5.1zzzzzzz546: giọng ở MỘT chỗ — khối xưng hô + làm sạch hình thức lời gửi khách nằm ở giong.py (tên cũ giữ cho các chỗ gọi).
from .giong import (bo_da_dau as _bo_da_dau, bo_gach_cheo as _bo_gach_cheo, bo_markdown as _bo_markdown, khoi_xung_ho,  # noqa: F401
                    mo_dau_da as _mo_dau_da)
from .mua import hom_nay_vn, luc_xem_iso  # SRS-5.1zzzzzzz553
from .mua import (co_tieu_chi, giong_sdt_sai, khoi_can_cho_khach, khoi_can_lap_viec, khoi_cau_hoi_cho, khoi_lich_dang_cho, khoi_lich_lap_viec,
                  khoi_nhu_cau, khoi_viec_vua_ghi,
                  lenh_tra_loi, nhan_nhu_cau, nhan_tu_du_lieu, nhu_cau_cua, tim_sdt)
from . import agent_ban, agent_gop, agent_mua
from .kho_anh import la_uuid
from .kho_tep import MediaStore, KhoTepError, extension_for, listing_folder, sanitize_filename

# Headroom so the token cap never truncates a reply. The model controls actual length
# via the prompt (brief while chatting, full ad when asked / complete).
REPLY_MAX_TOKENS = 4096
# SRS-5.1zzzzzzz240 (OPEN-28 b, FR-160): từ tin BÁN thứ mấy trong rổ thì phí tính như môi giới.
TIN_BAN_LA_MOI_GIOI = 3
# SRS-5.1zzzzzzz241 (OPEN-59 a): ô thuộc RIÊNG loại giao dịch (giá, điều kiện bán / thuê) — không chép sang tin cặp bán ↔ cho thuê.
O_GIA_RIENG_LOAI_GD = frozenset({"gia", "thuong_luong", "thue_phi", "thanh_toan", "hd_thue_con", "co_hdt", "thu_nhap_thue",
                                  "chinh_sach_thanh_toan", "phi_chuyen_nhuong", "dong_tien_thue", "muc_coc", "truot_gia"})
# SRS-5.1zzzzzzz210: giá trị `Conversation.so_nhan` của số Zalo tư vấn người mua (bridge gửi `so_nhan`); "" = số ký gửi.
SO_TU_VAN = "tu_van"
# SRS-5.1zzzzzzz461: tin khách cách tin khách trước từ chừng này trở lên = mở lại cuộc chat (ca thật 13/11: 01:14 → 12:20 "em ơi").
PHIEN_MOI_GIAY = 6 * 3600

# Extracted trạng-thái intent → the stored Listing.status value.
STATUS_MAP = {"da_ban": "đã bán", "dung_ban": "dừng bán", "da_cho_thue": "đã cho thuê",
              "da_coc": "đã cọc", "khong_rao": "không rao", "thoi_dang_ky": "thôi đăng ký",
              "rao": "đang bán"}

# AOND NEVER deletes a seller's data. A seller can only RAO (advertise), stop advertising
# (KHÔNG RAO — hidden but kept), or withdraw (THÔI ĐĂNG KÝ — kept). The old "remove/clear" ops
# flip to this status instead of dropping the row, so nothing is ever lost and everything is
# reversible by rao-ing again.
KHONG_RAO = "không rao"
THOI_DANG_KY = "thôi đăng ký"

# Max PHOTOS stored per listing (documents/PDFs aren't capped). The bot still SEES every
# photo the seller sends (vision reads them all); this only bounds what's KEPT in the kho
# gốc, so a seller dumping 100 photos of one căn can't balloon storage.
MAX_PHOTOS_PER_LISTING = 20

# Hard cap on the TOTAL bytes of one send (all files/links/folders together). Over this we
# don't try to process it (a big vision/transcription job on Zalo would time out / cost a lot)
# — we escalate to a human admin who can open the chat and handle it. Keep in step with the
# fetcher's per-file guard in fetch.py.
MAX_SEND_BYTES = 20 * 1024 * 1024  # 20 MB

log = logging.getLogger(__name__)

# SRS-5.1zzzzzzz460: tóm trang web khách gửi trong chat — dòng đầu cho engine biết loại trang (lưu tri thức dự án khi là trang dự án).
KHOI_DOC_LINK_WEB = (
    "Bạn đọc nội dung một trang web khách gửi vào chat nhà đất. Dòng đầu ghi đúng một trong ba: \"LOẠI: tin_rao\" (trang rao một / vài căn), "
    "\"LOẠI: du_an\" (trang giới thiệu dự án), \"LOẠI: khac\". Sau đó ghi gọn tối đa 12 gạch đầu dòng, chỉ những điều trang thật sự viết:\n"
    "- tin rao: loại nhà, địa chỉ / khu vực, giá, diện tích, ngang × dài, số tầng, phòng ngủ / WC, hướng, pháp lý, đường / hẻm, điểm nổi bật;\n"
    "- dự án: tên dự án, chủ đầu tư, vị trí, quy mô, loại sản phẩm, tiện ích, pháp lý, tiến độ, giá công bố;\n"
    "- trang khác: một câu trang nói về gì.\n"
    "Phần liên hệ người đăng (tên, số điện thoại, Zalo) bỏ qua. Số liệu giữ đúng như trang ghi."
)


def _image_count(media: list[dict[str, str]]) -> int:
    """How many of a listing's stored media are photos (not PDFs/docs)."""
    return sum(1 for r in media if not (r.get("filename") or "").lower().endswith(".pdf") and not r.get("an"))   # "an": chủ đồng ý ẩn (SRS-425)


TRONG_SO_ANH = 0.3   # SRS-5.1zzzzzzz423 (chủ dự án 12/11): ảnh thật chiếm 30% độ đủ của tin — bản trước chỉ đếm ô, đủ ô là 100/100 dù 0 ảnh


def qc_anh_cua(li: "Listing") -> dict:
    """Kết quả Image LQC lần gần nhất của tin (`_qc_anh`, SRS-422) — rỗng khi chưa chấm."""
    try:
        qc = json.loads(li.prop.fields.get("_qc_anh") or "{}")
    except ValueError:
        return {}
    return qc if isinstance(qc, dict) else {}


def so_anh_tinh_diem(li: "Listing") -> int:
    """Ảnh được tính điểm = MỌI ảnh đã lưu vào tin. Ảnh Image LQC nghi không phải căn KHÔNG bị trừ — QC hỏi lại chủ một câu khéo (chủ dự
    án 12/11: "đừng khó quá, lỡ người thật người ta khó chịu, hỏi thêm thông tin ảnh chứ ko phải 0 điểm"). Ảnh lúc gửi bị AI chấm là ảnh
    mạng / phối cảnh / logo bên khác thì không được lưu (OPEN-53, không lên web) nên không vào đây."""
    return _image_count(li.media or [])


def chat_luong_anh(li: "Listing") -> float | None:
    """Điểm Image LQC cho bộ ảnh (0–1: lột tả căn và thế mạnh tới đâu) — None khi chưa chấm (SRS-5.1zzzzzzz424)."""
    d = qc_anh_cua(li).get("diem")
    return max(0.0, min(float(d), 100.0)) / 100 if isinstance(d, (int, float)) and not isinstance(d, bool) else None


TRU_MOI_MANG = 0.025    # SRS-5.1zzzzzzz520: xem `do_du_tin`
SAN_CHAT_LUONG = 0.75   # SRS-5.1zzzzzzz424: điểm QC chỉ chỉnh nhẹ — bộ ảnh QC chấm 0 vẫn giữ 3/4 phần ảnh theo số lượng


def do_du_tin(li: "Listing", anh_du: int, so_anh: int | None = None) -> float:
    """Độ đủ của MỘT tin = 70% ô + 30% ảnh. Một nguồn cho điểm tin ở chat, bridge, phiếu hạng.
    Phần ảnh (SRS-5.1zzzzzzz424, chủ dự án 12/11 "Có, dùng điểm QC" + "đừng khó quá"): theo SỐ LƯỢNG (đủ `anh_du` tấm là trọn), nhân hệ số
    chất lượng từ điểm Image LQC trong khoảng 0,75–1 — tối đa mất một phần tư phần ảnh (khoảng 4 / 100 điểm tin), không bao giờ về 0.
    Tin chưa được QC chấm thì chỉ theo số lượng; QC chấm lại mỗi khi bộ ảnh đổi."""
    if so_anh is None:
        so_anh = so_anh_tinh_diem(li)
    so_luong = min(so_anh / max(anh_du, 1), 1.0)
    cl = chat_luong_anh(li)
    phan_anh = so_luong if cl is None else so_luong * (SAN_CHAT_LUONG + (1 - SAN_CHAT_LUONG) * cl)
    # SRS-5.1zzzzzzz520 (bản anh Luận: mỗi mảng BOA một điểm chất lượng cộng vào điểm uy tín): pháp lý / vị thế / giá chỉnh nhẹ như ảnh —
    # mỗi mảng tối đa mất `TRU_MOI_MANG` (2,5 / 100 độ đủ, đúng bằng mức của mục 10 điểm trên DB `diem_tin`); mảng chưa chấm thì không trừ.
    from .diem_boa import chat_luong_boa
    boa = chat_luong_boa(li)
    tru = sum(TRU_MOI_MANG * (1 - boa[m]) for m in ("phap_ly", "vi_the", "gia") if m in boa)
    return max((1 - TRONG_SO_ANH) * li.prop.completeness() + TRONG_SO_ANH * phan_anh - tru, 0.0)

# 19/10/2026 (SRS-5.1zzzzzzz55): các bộ dò từ khoá _looks_descriptive / _wants_project_facts / _wants_media /
# _looks_like_reference_doc / _affirms / _denies đã gỡ — lượt AI lập thao tác đọc theo nghĩa (xin_xem_ban_ve, cau_hoi_du_an,
# mo_ta_du_an, xac_nhan_xoa, kèm trích dẫn) và _la_tai_lieu_chung đọc bản đọc ảnh.

# Chuỗi bridge gán cho MỌI sticker Zalo (bot/bridge-zca/index.mjs, SRS-5.1zzzzzzz22): zca-js không cho biết sắc thái.
def _ten_tep_that(ten: str | None) -> bool:
    """Tên tệp có nghĩa. Máy chủ ảnh Zalo trả tên "undefined" (22/10/2026: "Em đã nhận: undefined") — tên rác coi như không có tên."""
    return bool(ten) and str(ten).strip().lower() not in ("undefined", "null", "none", "nan", "unknown", "file", "image")


from .sticker import la_sticker  # noqa: E402  (một nguồn ở sticker.py, SRS-5.1zzzzzzz122)
from .sticker import Y_NGHIA as STICKER_Y_NGHIA, ra_van_ban as ra_van_ban_sticker  # noqa: E402  (SRS-5.1zzzzzzz255)

# Max tool-calling steps in one agent turn (a safety cap so the loop can't run away).
MAX_AGENT_STEPS = 6

# The TOOL-usage rules appended to the seller-chat system prompt when the seller is in a project
# with an inventory: the model reasons over the sales-mode prompt AND has these tools — it decides
# per turn whether to query the catalog / add a căn / learn a fact / ask for a link, WITHOUT a
# keyword gate (that's the point of "Mảnh B": no code catching each case).
KHOI_TIN_DANG_HIEN_NGOAI_CHAT = (
    "\n\n=== TIN NÀY ĐANG HIỂN THỊ TRÊN WEB (tạo ngoài cuộc chat — em CHƯA từng gửi bản tin nào cho khách) ===\n"
    "Điều khách vừa bổ sung / sửa đã được hệ thống ghi thẳng vào tin đang hiển thị — không có bản nháp nào chờ duyệt. Việc lượt này: khách "
    "có bổ sung thì nói ngắn đã cập nhật.\n"
)

_AGENT_TOOL_GUIDE = (
    "\n\n=== CÔNG CỤ TRA RỔ HÀNG DỰ ÁN (kiến thức CHUNG) ===\n"
    "Em có công cụ tra dự án. Tự quyết khi nào cần dùng:\n"
    "- Khách nhắc một căn theo ĐẶC ĐIỂM ('căn góc', 'lớn nhất', 'view hồ', 'rẻ nhất') → dùng "
    "tim_can/tra_can để xác định ĐÓ LÀ MÃ SỐ CĂN NÀO. ĐỪNG đoán, ĐỪNG tạo căn rỗng/tin rác.\n"
    "- Khách hỏi về MẪU NHÀ ('mẫu Cosmo Gen 2', 'căn này mấy tầng/mấy phòng', 'bố trí sao') → "
    "tra_mau_nha để lấy thông số CHUNG của mẫu (đã lưu sẵn). Đây KHÔNG phải 'tra internet' — là "
    "kiến thức chung ĐÃ CÓ. TUYỆT ĐỐI đừng nói 'em không tra cứu được' khi tra_mau_nha có dữ liệu.\n"
    "- Thiếu thông tin CÔNG CỘNG (số căn/quy hoạch/chủ đầu tư...) → du_lieu_du_an để biết thiếu "
    "gì; nói thật là chưa có và XIN khách LINK trang tin cậy (em đọc & lưu lại). ĐỪNG bịa.\n"
    "- Khách cho dữ kiện CÔNG CỘNG mới về căn (diện tích, góc, quy cách bàn giao...) → ghi_nho_can/"
    "ghi_nho_du_an (kèm `nguon`) để lưu vào kiến thức chung, seller sau cũng hưởng.\n"
    "- Thêm căn vào rổ: them_can_vao_ro khi đã RÕ mã căn hoặc khách đã xác nhận (tự lấy mẫu/diện "
    "tích/quy cách từ kho chung).\n"
    "- NGƯỜI ĐANG CHAT CHÍNH LÀ NGƯỜI RAO (chủ nhà / môi giới) đang gửi bán căn của họ. GIÁ họ "
    "chào là thông tin CỦA HỌ: khi họ báo/hỏi giá, hãy TIẾP NHẬN và ghi vào RỔ của họ, hoặc nói "
    "lại giá em đang có. TUYỆT ĐỐI KHÔNG coi họ như bên thứ ba, KHÔNG nói 'để em kết nối với bên "
    "rao', KHÔNG xin số điện thoại 'để chuyển cho bên bán' — HỌ chính là bên bán.\n"
    "- 'Giá là của riêng người rao' CHỈ có nghĩa: đừng đưa giá này thành kiến thức CHUNG của dự "
    "án, và đừng lấy giá của người rao KHÁC áp lên. KHÔNG có nghĩa là né người rao đang chat.\n"
    "- Căn/mẫu/diện tích/quy cách bàn giao/quy hoạch là kiến thức CHUNG (dùng lại). Chỉ khẳng "
    "định thông tin công cộng khi CÓ NGUỒN.\n"
    # SRS-5.1zzzzzzz105 (bắn thử KB5 21/10: khách nói dtsd 245 m², mẫu Fusion trong kho 195 m² → bot đòi số lô, khách "rao tin này
    # giúp mình", "ok", "ok" mà ba lượt vẫn không đăng). Kho dự án là để GỢI Ý, lời người rao về căn CỦA HỌ là nguồn của ô tin.
    "- Số khách nói về căn của họ KHÁC thông số chung của mẫu / dự án (diện tích sàn, số tầng…): được hỏi lại MỘT lần cho chắc. "
    "Khách giữ số đó, lờ đi hay bảo đăng thì THEO LỜI KHÁCH và đi tiếp — KHÔNG đòi số lô / mã căn mới chịu đăng, KHÔNG từ chối "
    "soạn bản tin vì lệch kho (mã căn có thì tốt, không có vẫn nhận — chủ dự án 20/10/2026).\n"
)


# A sổ đỏ / legal cert in a PROJECT is treated as SHARED knowledge for its LAND facts, but the
# owner's IDENTITY must be stripped before it is stored/relayed (user decision 2026-07). These
# power a deterministic backstop under the LLM redaction in build_transcribe_instruction.
_PII_ID_RE = re.compile(r"(?<!\d)\d{9}(?:\d{3})?(?!\d)")              # CMND (9) / CCCD (12) digits
_PII_OWNER_RE = re.compile(                                          # a "Chủ sở hữu: <tên>" field
    # Personal-identity FIELD labels — the ":" requirement keeps "Ông:/Bà:" from catching a place
    # name like "Bà Rịa" (no colon). The property's own address ("Địa chỉ:" in the thửa section) is
    # a LAND fact and is left alone; only the owner's residence ("... thường trú") is stripped.
    r"(?im)^(\s*[-*>#]*\s*(?:họ và tên|họ tên|chủ sở hữu|chủ hộ|người sử dụng đất|"
    r"người mua|người bán|bên mua|bên bán|đại diện|ông|bà|năm sinh|ngày sinh|"
    r"địa chỉ thường trú|nơi thường trú)\s*[:：]).*$")
# TITLE markers of a legal cert (with diacritics — DON'T use ambiguous "so do", which collides
# with "sơ đồ"/site-map). A phân-lô/quy-hoạch title has none of these, so it's never retitled.
_LEGAL_TITLE_HINTS = ("sổ đỏ", "sổ hồng", "gcn", "gcnqsdđ", "giấy chứng nhận")


def _redact_personal_data(text: str) -> str:
    """Strip personal IDENTITY from a doc kept as SHARED project knowledge: blank the value of an
    owner/party field, and any CMND/CCCD or phone number. LAND facts (diện tích, thửa, tờ, quy
    hoạch) are untouched. Deterministic backstop under the LLM redaction — belt and braces so a
    sổ đỏ AOND relays never carries someone's name/ID even if the model slips."""
    if not text:
        return text
    text = _PII_OWNER_RE.sub(r"\1 [đã ẩn]", text)
    text = che_giay_to(text, thay="[đã ẩn]")  # CCCD có dấu ngăn / CMND sát chữ; dãy liền vẫn do `_PII_ID_RE` dưới (SRS-5.1zzzzzzz317)
    text = che_sdt(text, thay="[đã ẩn]")      # mẫu SĐT không bắt dãy 9/12 số của `_PII_ID_RE`
    text = _PII_ID_RE.sub("[đã ẩn]", text)
    return text


def _redact_doc_title(title: str) -> str:
    """A legal-cert filename often embeds the owner's name + certificate serial (e.g. 'NPD_50 …
    GCNQSDĐ 933551 … Vũ Ngọc Nga'). Replace it with a neutral, personal-data-free label. Gated on
    a LEGAL-CERT title marker so a phân-lô/sơ-đồ title is never renamed."""
    low = (title or "").lower()
    if not any(h in low for h in _LEGAL_TITLE_HINTS):
        return title
    m = re.search(r"(?:căn|can|npd|lô|lo|c)[\s_#]*(\d+)", low)
    return f"Sổ đỏ / GCN QSDĐ căn {m.group(1)}" if m else "Sổ đỏ / GCN QSDĐ (đã ẩn thông tin cá nhân)"


# DESTRUCTIVE basket ops never apply on the first read — they wait for the seller to CONFIRM, so a
# misread/garbled message can't wipe the rổ. (See Conversation.pending_destructive.)
_DESTRUCTIVE_OPS = {"clear", "keep_only", "remove"}


# Ô PHÂN LOẠI (mã slug AI đọc theo nghĩa) — không qua cổng bằng chứng lời khách (SRS-5.1zzzzzzz73; bắn thử lần 5: model không trích
# cho loai_hinh, "nha_pho" không phải chữ khách gõ, tin thành chua_ro).
_GIA_CHUA_RO_RE = re.compile(r"\d[.,]?x+(?!\d)", re.I)   # "6.x", "6,x tỷ", "5x tỷ" — không khớp kích thước "4x16"
_O_PHAN_LOAI = frozenset({"loai_hinh", "co_hdt"})   # `co_hdt` (SRS-5.1zzzzzzz197): "co" / "khong" AI đọc từ hiện trạng, quyết có hỏi tiền thuê không
# Ô mang SỐ ĐO (diện tích, giá, kích thước, số tầng / phòng…) — chỉ những ô này được nhận theo số (`_so_khop`). Ô chữ (thương lượng,
# pháp lý, hiện trạng…) phải khớp nguyên văn: bắn thử 19/10, khách "giá 8,5 tỷ" → AI ghi thuong_luong "thu về 8,5 tỷ", số 8,5 có
# trong lời khách nên lọt (SRS-5.1zzzzzzz76). Danh sách theo schema ô của chính hệ thống, không đọc lời khách.
_O_SO_DO = frozenset({"gia", "dien_tich", "dien_tich_dat", "dien_tich_nha", "kich_thuoc", "mat_tien", "so_tang", "so_phong_ngu",
                      "so_phong", "lo_gioi_duong", "tho_cu", "chieu_cao_tran", "tai_trong_san", "phi_quan_ly", "phi_gui_xe",
                      "muc_coc", "dong_tien_thue", "thu_nhap_thue", "gia_dien_nuoc", "ket_cau", "tang_toa"})

# Dấu đầu lượt "lời AI tả ảnh chụp thật" trong lịch sử — không phải lời khách, không làm bằng chứng ô tin (SRS-5.1zzzzzzz73).
DAU_TA_ANH_CHUP = "[Khách gửi ảnh chụp:"


def _hai_chieu_lo(fields: dict) -> str | None:
    """Ô mang hai chiều lô dạng "4 x 11m" — kích thước trước, diện tích đất sau (SRS-5.1zzzzzzz93 / 96)."""
    return next((str(x) for x in (fields.get("kich_thuoc"), fields.get("dien_tich_dat"))
                 if x and re.search(r"\d\s*m?\s*[x×*]\s*\d", str(x), re.I)), None)   # "4m x 4.5m" (cham Đợt 4: bản cũ bỏ sót chữ m)


def _vai_co_bang_chung(trich: str | None, loi_khach: list[str]) -> bool:
    """Vai người rao nhận khi AI (đọc theo NGHĨA) trả vai kèm cụm trích nằm nguyên trong một tin khách gần đây (SRS-5.1zzzzzzz213). Không còn
    đòi cụm phải có chữ "chính chủ / môi giới…" (`_VAI_RE`, bỏ ở SRS-5.1zzzzzzz320): "tôi không phải chính chủ" vẫn có chữ đó nên lọt."""
    t = str(trich or "").strip()
    return bool(t) and any(_trich_dan_khop(t, c) for c in loi_khach)


def _goi_dung_vung(li: "Listing", ref: str) -> bool:
    """Cụm gọi căn có nêu đúng quận / phường của căn không — so với ô đã ghi, "Quận 8" / "Q.8" / "Thủ Đức" (SRS-5.1zzzzzzz559)."""
    r = bo_dau(ref)
    for o, dau in (("quan", "quan|q"), ("phuong", "phuong|p")):
        ten = re.sub(r"^(?:(?:quan|huyen|thanh pho|tp|thi xa|thi tran|phuong|xa)\b|[qp](?=\.?\s*\d))\.?\s*", "", bo_dau(li.prop.fields.get(o)).strip())
        if ten and re.search((rf"\b(?:{dau})\.?\s*" if ten.isdigit() else r"\b") + re.escape(ten) + r"\b", r):
            return True
    return False


def _trich_dan_khop(trich: str | None, cau: str | None) -> bool:
    """Cụm AI trích có nằm NGUYÊN trong câu khách không (bỏ dấu, bỏ dấu câu, gộp khoảng trắng) — AI đọc nghĩa, code chỉ kiểm bằng
    chứng. Dấu câu bỏ từ SRS-5.1zzzzzzz107 (bắn thử 207: khách "quận Đống Đa, Hà Nội", AI trích bỏ dấu phẩy → trượt, tin Hà Nội lọt
    vùng); chữ và số vẫn phải khớp nguyên."""
    gon = lambda s: re.sub(r"\s+", " ", bo_dau(str(s or "")).lower()).strip()
    t = gon(trich)
    if t and t in gon(cau):
        return True
    # Cụm chỉ có ký hiệu (tim "❤️" khi khách thả cảm xúc) bỏ dấu câu là rỗng — chỉ so kiểu trên.
    tron = lambda s: re.sub(r"\s+", " ", re.sub(r"[^\w\s/]", " ", s)).strip()
    t2 = tron(t)
    return bool(t2) and t2 in tron(gon(cau))


_TIEN_TO_ID_THU = ("thu-", "b15-", "hoi-", "z-", "e2e-", "b-", "lx-", "do-")   # cùng danh sách với hàm DB la_id_thu (FR-245)


def _dap_ok_qua_dai(reply: str) -> bool:
    """Lời đáp một cái "ok" của khách mà dài hơn MỘT câu ngắn: quá 15 từ hoặc từ hai câu trở lên (SRS-5.1zzzzzzz232)."""
    cau = [c for c in re.split(r"[.!?…]+\s*|\n+", reply or "") if c.strip()]
    return len((reply or "").split()) > 15 or len(cau) > 1


def _ly_do_trinh_nhap(reply: str) -> list[str]:
    """Lượt trình bản nháp chưa đạt (SRS-5.1zzzzzzz204): không ra bản tin, hoặc bản tin thiếu câu mời chốt nhắn Zalo (khối 4 AD_FORMAT)."""
    if _la_ban_nhap(reply) and "zalo" in reply.lower():
        return []
    return [("Lượt này CHƯA phải bản tin rao." if not _la_ban_nhap(reply) else "Bản tin thiếu CÂU MỜI CHỐT nhắn Zalo (khối 4).")
            + " Lượt này BẮT BUỘC gửi đúng bản tin rao theo CẤU TRÚC BẮT BUỘC ở trên (dòng mở, tiêu đề, mô tả, gạch đầu dòng, câu mời chốt nhắn "
            "Zalo, câu hỏi khách duyệt) — không đáp bằng lời chat."]


def _ai_co_y(v: object) -> bool:
    """Ý AI đọc theo nghĩa (Q5, SRS-5.1zzzzzzz328): chuỗi tóm ý khác rỗng hoặc True — không đòi cụm nguyên văn."""
    return v is True or (isinstance(v, str) and bool(v.strip()))


def _dat_co(f: dict, khoa: str, cu: str | None) -> None:
    """Trả cờ nội bộ của ô tin về giá trị trước lượt (None = xoá) — hoàn tác khối hỏi bị gỡ (Đợt 4, SRS-5.1zzzzzzz328)."""
    if cu is None:
        f.pop(khoa, None)
    else:
        f[khoa] = cu


def _tin_khach_sau_ban_nhap(conv: "Conversation") -> tuple[str | None, list[str]]:
    """(mốc của bản nháp 📋 gần nhất bot gửi, các tin khách gửi SAU bản nháp đó) — SRS-5.1zzzzzzz247. Không có bản nháp → (None, [])."""
    sau: list[str] = []
    for t in reversed(conv.history):
        if t.role == "assistant" and "📋" in (t.content or ""):
            return repr(t.at), sau
        if t.role == "user" and t.content:
            sau.append(t.content)
    return None, []


def cho_duyet_ban_nhap(conv: "Conversation") -> bool:
    """Có bản nháp 📋 đang chờ khách duyệt (đã trình, bản gần nhất CHƯA duyệt) — SRS-5.1zzzzzzz364: lượt khách chỉ thả cảm xúc chỉ được xử lý
    khi đang chờ duyệt (thả tim = đồng ý, FR-142)."""
    if not getattr(conv, "listing_proposed", False):
        return False
    moc, _ = _tin_khach_sau_ban_nhap(conv)
    return moc is not None and conv.prop.fields.get("_duyet_ban") != moc


_XUNG_HO_CAU_RE = re.compile(r"(?<![\wÀ-ỹ/])(Anh/chị|anh/chị|Em|em)(?![\wÀ-ỹ/])")


def _xung_ho_cau(cau: str, goi: str, toi: str) -> str:
    """Câu CODE ghép (không qua model) viết sẵn "anh/chị" + "em" → đúng cách khách xưng (SRS-5.1zzzzzzz250, luật CLAUDE.md "câu code ghép gọi khách
    bằng {goi}"). Đổi một lượt (khách xưng em: "anh/chị" → "em" và "em" → "anh" không giẫm nhau). Chỉ dùng cho mảnh chữ do code viết — lời model
    đã theo khối xưng hô, đổi nữa là sai ("em" trong lời model có thể là cách gọi khách)."""
    if goi == "anh/chị" and toi == "em":
        return _bo_gach_cheo(cau, goi)   # OPEN-62: câu code gửi thẳng cũng không gạch chéo (SRS-5.1zzzzzzz536)
    hoa = lambda s: s[:1].upper() + s[1:]
    bang = {"anh/chị": goi, "Anh/chị": hoa(goi), "em": toi, "Em": hoa(toi)}
    return _XUNG_HO_CAU_RE.sub(lambda m: bang[m.group(1)], cau)


def _nhieu_cau_hoi(loi: str) -> bool:
    """Lời bot hỏi khách quá MỘT câu (SRS-5.1zzzzzzz252, chủ dự án 28/10: "dặn hỏi 1 câu rồi mà nó lại hỏi nhiều thế"). Đếm dấu "?" kết câu
    trong lời CHAT — bỏ phần bản tin (từ dòng mở 📋: câu hỏi trong tin rao là của bản tin) và dấu "?" trong đường dẫn. Luật hình thức, không đoán ý."""
    chat = (loi or "").split("📋", 1)[0]
    chat = re.sub(r"https?://\S+", " ", chat)
    return len(re.findall(r"\?+", chat)) > 1




def ghi_trang_thai_so(f: dict, loai_gt: object) -> None:
    """Ảnh sổ là bằng chứng trực tiếp về giấy tờ (SRS-5.1zzzzzzz426): sổ hồng / sổ đỏ → có sổ + cờ `_da_doc_so` (câu xin ảnh sổ sau đăng
    không hỏi lại) — đã biết sổ riêng / sổ chung thì giữ (SRS-435); HĐMB → `hdmb` khi chưa biết có sổ. Một chỗ cho ảnh sổ gửi lẻ và ảnh sổ
    trong lô ảnh (SRS-5.1zzzzzzz432)."""
    loai = loai_phap_ly(f)
    if loai_gt in ("so_hong", "so_do"):
        if loai is None or not loai.la_so:
            f["_phap_ly_trang_thai"] = "so_hong"
        f["_da_doc_so"] = "1"
    elif loai_gt == "hdmb" and (loai is None or not loai.la_so):
        f["_phap_ly_trang_thai"] = "hdmb"


def _la_id_thu(user_key: str | None) -> bool:
    """ID thử của các ô bắn thử — chỉ để log thêm chi tiết (lời khách thật không vào log)."""
    return str(user_key or "").startswith(_TIEN_TO_ID_THU)


def _vai_tren_so_nay(conv: "Conversation") -> bool:
    """SRS-5.1zzzzzzz417: vai hiện tại được đặt trên CHÍNH số Zalo khách đang nhắn (dữ liệu cũ chưa có `so_vai` → coi như cùng số). Khác số thì
    vai cũ chưa phải vai của lượt này: lượt đó do người đọc trung lập đọc, không giao cho agent / form của vai cũ (prompt của chúng dựng sẵn vai
    đó — kịch bản production 11/11: agent mua đọc "chào em" ở số ký gửi thành "buy")."""
    return conv.so_vai is None or conv.so_vai == (SO_TU_VAN if conv.so_nhan == SO_TU_VAN else "ky_gui")


def _mua_cu_mo_lai(conv: "Conversation") -> bool:
    """SRS-5.1zzzzzzz461 (chủ dự án 13/11: "chat chào em mà nó nhầm sang mua… nhắn đúng con Ai Ơi Nhà Đất"): vai mua đặt từ cuộc chat trước, khách
    mở lại cuộc chat ở số KÝ GỬI sau quãng nghỉ dài — lượt này do người đọc trung lập đọc ý (như đổi số, SRS-417), không giao agent mua."""
    return conv.role == "buyer" and conv.phien_moi and conv.so_nhan != SO_TU_VAN


def _form_mua_gon(conv: "Conversation") -> bool:
    """Lượt lập thao tác của khách MUA dùng form gọn (SRS-5.1zzzzzzz293): prompt + schema chỉ phần phía mua, bỏ phần thao tác rổ hàng người bán
    (≈ một nửa chữ, schema 36 → 16 khoá). Mọi khách mua (công tắc FORM_MUA_GON gỡ ở Đợt 8, SRS-5.1zzzzzzz319) — trên số đặt vai (SRS-417),
    trừ lượt mở lại cuộc chat ở số ký gửi (SRS-461)."""
    return conv.role == "buyer" and _vai_tren_so_nay(conv) and not _mua_cu_mo_lai(conv)


def _form_ban_gon(conv: "Conversation") -> bool:
    """Lượt lập thao tác của NGƯỜI BÁN (vai đã rõ từ lượt trước) dùng form gọn (SRS-5.1zzzzzzz303): bỏ mục việc khách mua và ba khoá phía mua.
    Mọi người bán (công tắc FORM_BAN_GON gỡ ở Đợt 8, SRS-5.1zzzzzzz319) — trên số đặt vai (SRS-417)."""
    return conv.role == "seller" and _vai_tren_so_nay(conv)


# Vòng agent gộp phía mua (SRS-5.1zzzzzzz380, `Engine._loc_nhu_cau`): nhãn bộ nhu cầu AI đặt (không qua cổng trích) và ô nhu cầu là SỐ (cụm trích
# nhận khi mọi số có trong lời khách — "dưới 7 tỉ" → ngan_sach_den "7 tỷ"). Danh sách khoá schema, không phải từ khoá đọc lời khách.
_NHAN_NHU_CAU = ("nhu_cau", "nhu_cau_moi", "nhu_cau_thoi")
_O_SO_MUA = ("ngan_sach", "ngan_sach_tu", "ngan_sach_den", "dien_tich_mong_muon", "dien_tich_tu", "dien_tich_den", "so_phong_ngu",
             "so_tang_mong_muon")


def _loc_viec_mua(mua: dict) -> dict:
    """Việc khách mua AI đọc ra ở lượt lập thao tác — NHẬN LUÔN theo ý AI đọc (SRS-5.1zzzzzzz281, chủ dự án 29/10: "sửa để ai hiểu ý khách, thực
    thi đúng ý khách"). Bản trước (SRS-232 / 280) đòi mỗi việc có cụm NGUYÊN VĂN trong lời khách — AI sửa chính tả / diễn lại / chuẩn tên dự án
    là việc bị bỏ im lặng (câu hỏi chủ nhà, giờ hẹn "mai 9h" → "9h sáng 30/10", tên dự án gõ sai). Code chỉ chuẩn hoá KIỂU; mã căn kiểm với kho ở
    `_viec_mua`, các đường ghi DB đều gộp trùng (lịch hẹn một dòng mỗi căn, `interests` merge) nên AI chép lại việc lượt trước không nhân đôi."""
    ra: dict = {}
    for k in ("hen_xem", "hoi_chu_nha", "hoi_du_an", "ly_do", "tim_du_an", "du_an_khu_vuc", "can_cu_the"):
        v = str(mua.get(k) or "").strip()
        if v:
            ra[k] = v
    if "du_an_khu_vuc" in ra and str(mua.get("du_an_khu_vuc_chuan") or "").strip():
        ra["du_an_khu_vuc_chuan"] = str(mua["du_an_khu_vuc_chuan"]).strip()[:60]
    for k in ("xin_anh", "khong_hop", "quan_tam"):
        if mua.get(k) is True:
            ra[k] = True
    if mua.get("ngung_bao") in ("tat", "bat"):
        ra["ngung_bao"] = mua["ngung_bao"]
    huy = mua.get("huy_hen")
    if huy:
        ra["huy_hen"] = [str(m) for m in huy] if isinstance(huy, list) else [str(huy)]
    if ra and mua.get("ma_can"):
        ra["ma_can"] = mua["ma_can"]
    return ra


def _chu_co_trong_loi_khach(cum: str | None, loi_khach: list[str]) -> bool:
    """Cụm AI GHÉP từ nhiều tin ngắn của khách ("9h sáng thứ 7" từ "thứ 7" / "sáng nhé" / "9h", SRS-5.1zzzzzzz153) có bằng chứng không:
    MỌI chữ / số của cụm đều nằm trong lời KHÁCH (vài lượt gần nhất, không tính lời bot). Cụm có chữ khách chưa từng nói thì không nhận."""
    tach = lambda s: set(re.findall(r"[0-9a-z]+", re.sub(r"\s+", " ", bo_dau(str(s or "")).lower())))
    can = tach(cum)
    return bool(can) and can <= set().union(*(tach(x) for x in loi_khach)) if loi_khach else False


def _so_khop(trich: str | None, gia_tri: str | None, loi_khach: str) -> bool:
    """Ô có SỐ: model hay viết lại đơn vị trong cụm trích ("170m²" khi khách gõ "170m vuông", "8.5 tỷ" khi khách gõ "8,5 tỷ").
    Nhận khi cụm trích có số và mọi số của cụm trích đều có trong lời khách (SRS-5.1zzzzzzz73) — giá trị ô có thể là số TÍNH ra
    (4,5x11 → 49,5m²) nên không đòi. Ô không có số (thương lượng, mới xây…) vẫn phải khớp nguyên văn."""
    def so(x: str | None) -> set[str]:
        x = re.sub(r"(?i)m\s*[2²]", "m", str(x or ""))          # "m2" / "m²" là đơn vị, không phải số
        return {n.replace(",", ".") for n in re.findall(r"\d+(?:[.,]\d+)?", x)}
    o_trich = so(trich)
    # Diện tích tính từ kích thước khách gõ ("4,5x11" → 49,5): tích là số có trong lời khách theo nghĩa, code tính, không đoán.
    tich = {(str(int(a)) if a.is_integer() else str(a)) for a in (
        round(float(x.replace(",", ".")) * float(y.replace(",", ".")), 2)
        for x, y in re.findall(r"(\d+(?:[.,]\d+)?)\s*m?\s*[x*X×]\s*(\d+(?:[.,]\d+)?)", loi_khach or ""))}
    return bool(o_trich) and o_trich <= so(loi_khach) | tich


# Ô GHÉP / ĐỐI CHIẾU KHO — giá trị không đòi nằm trong lời khách (SRS-5.1zzzzzzz86): địa chỉ là bản GHÉP nhiều lượt và có cổng chuẩn
# hoá một cửa phía DB (chuan_dia_ban, tim_duong); tên dự án đối chiếu kho `projects` (`cung_ten_du_an`) — kho là bằng chứng.
_O_GHEP = frozenset({"dia_chi", "phuong", "quan", "duong", "du_an"})
# Đơn vị của ô số đo — model hay viết lại ("tỉ" → "tỷ", "3 lầu" → "4 tầng", "4,5x11" → "49,5m²"); chữ khác trong giá trị số đo vẫn
# phải có trong lời khách. Bảng theo schema ô số đo của hệ thống, không đọc ý khách.
_DON_VI = frozenset({"m", "met", "ty", "ti", "trieu", "tr", "k", "ngan", "nghin", "usd", "thang", "nam", "ha", "tang", "lau", "x"})


def _tu(s: str | None) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", bo_dau(re.sub(r"(?i)m\s*[2²]", "m", str(s or ""))).lower()))


GIA_TRI_NGUYEN_CAU_TU = 10   # giá trị ô dài từng này từ mà bằng ĐÚNG cả tin khách = AI chép nguyên câu, không trích cụm


def _gia_tri_la_cau(k: str, v: str, tin_khach: str, dap_cau_hoi: bool = False) -> str | None:
    """Giá trị ô là CÂU chứ không phải dữ liệu (SRS-5.1zzzzzzz218, chat anh Luận 26/10): câu hỏi ("?") hay nguyên cả tin khách dài (câu nhờ
    bot làm việc, câu kể lan man) bị chép vào ô. Chỉ so HÌNH THỨC — không đọc ý; ô ghép địa chỉ (`_O_GHEP`) được dài. Trả lý do, hoặc None.
    `dap_cau_hoi`: ô nằm trong câu bot vừa hỏi (`y_luot["_bot_vua_hoi"]`, AI đọc) — cả tin khách là câu ĐÁP, chính nó là dữ liệu ô
    (SRS-5.1zzzzzzz441, bắn thử LQC 12/11: "trước nhà vỉa hè rộng, đậu được 3 4 xe máy, ô tô thì đậu tạm" đáp câu chỗ đậu xe bị bỏ)."""
    v = (v or "").strip()
    if v.endswith("?"):
        return "giá trị ô là câu hỏi, không phải dữ liệu căn"
    gon = lambda x: re.sub(r"\s+", " ", re.sub(r"[^\w\s/]", " ", bo_dau(x or "").lower())).strip()
    if k not in _O_GHEP and not dap_cau_hoi and len(v.split()) >= GIA_TRI_NGUYEN_CAU_TU and gon(v) == gon(tin_khach):
        return "giá trị ô là nguyên cả câu khách nhắn — AI phải trích cụm dữ liệu, câu nhờ / dặn không phải ô tin"
    return None


def _gia_tri_chong_do(k: str, v: str, loi_khach: str) -> bool:
    """Giá trị ô có được lời khách CHỐNG ĐỠ không (SRS-5.1zzzzzzz86): mọi từ của giá trị phải có trong lời khách (ô số đo: trừ số —
    `_so_khop` lo — và đơn vị). Bắn thử KB1 20/10: khách "ngõ trước nhà rộng 3m", AI trích đúng cụm đó nhưng GHI ô `vi_he_xe` =
    "Ngõ rộng 3m, xe máy hoặc ô tô con vào được" rồi tin rao in "ô tô con vào thuận tiện" — cổng cũ chỉ kiểm cụm trích, không kiểm
    giá trị. Không đọc ý: chỉ so từ của giá trị với từ khách gõ."""
    du = _tu(loi_khach)
    if k in _O_SO_DO:
        return {w for w in _tu(v) if not w[0].isdigit()} <= du | _DON_VI
    return _tu(v) <= du


@dataclass
class Turn:
    role: str
    content: str
    at: float


@dataclass
class Listing:
    """One property in a seller's basket (rổ hàng). `listing_id` is the stable surrogate
    identity — never changes even if type/address is reclassified (see [[aioi-data-model]])."""

    listing_id: str = field(default_factory=lambda: uuid4().hex)
    prop: Property = field(default_factory=Property)
    listing_proposed: bool = False  # shown the draft ad & asked "hấp dẫn chưa"?
    history_start: int = 0  # index into the seller's history where THIS listing's turns begin
    status: str = "đang bán"  # đang bán / đã bán / dừng bán / đã cho thuê
    media: list[dict[str, str]] = field(default_factory=list)  # MediaRef.to_dict()s (kho Supabase Storage)
    doi_trang_thai: str | None = None  # SRS-5.1zzzzzzz559: khách vừa đổi trạng thái, chờ ghi xuống DB (None = DB là nguồn)

    def dat_trang_thai(self, trang_thai: str) -> None:
        self.status = self.doi_trang_thai = trang_thai

    @property
    def ma_tin(self) -> str:
        """Mã tin trên DB / web. Tin tạo từ chat: 8 ký tự đầu id. Tin tạo ngoài chat (CRM `admin_dang_tin` đặt mã `next_listing_code`, rổ mẫu
        SEED…) mang mã riêng ở khoá nội bộ `_ma_tin` do lúc nạp từ DB ghi (SRS-5.1zzzzzzz268) — id căn vẫn là uuid của dòng để ảnh vào đúng
        thư mục `<uuid>/` của tin."""
        return str(self.prop.fields.get("_ma_tin") or self.listing_id[:8]).upper()

    @property
    def display_status(self) -> str:
        """The lifecycle status as shown to the user. `status` defaults to the sale-oriented
        'đang bán' for every listing; for a RENTAL that reads wrong, so the default active state
        is displayed as 'đang cho thuê'. Terminal states (đã bán / đã cho thuê / dừng bán) are
        explicit and shown as-is."""
        if self.prop.is_rental and self.status == "đang bán":
            return "đang cho thuê"
        return self.status

    def label(self) -> str:
        """Short human label for disambiguation ("căn nào?"). Prefers the street address;
        falls back to a pre-sale project position (dự án + mã số căn) when there's no
        address yet, then the type, then a placeholder."""
        f = self.prop.fields
        loc = f.get("dia_chi")
        if not loc and f.get("ma_so_can"):
            loc = f"{f['du_an']} - {f['ma_so_can']}" if f.get("du_an") else f["ma_so_can"]
        loc = loc or f.get("duong") or self.prop.loai_hinh or "căn chưa rõ địa chỉ"
        model = f" · mẫu {f['unit_type']}" if f.get("unit_type") else ""
        gia = f" · {f['gia']}" if f.get("gia") else ""
        return f"{loc}{model}{gia} [{self.display_status}]"


@dataclass
class Conversation:
    """One seller (Zalo user). Holds the chat thread + a BASKET of listings (rổ hàng),
    with one active listing the chat is currently about. Seller-level state (role, score,
    assistant) is shared across all their listings (SRD §IV: user score = avg of listings)."""

    user_key: str
    assistant: Assistant
    history: list[Turn] = field(default_factory=list)
    last_ai_at: float | None = None  # for timeliness scoring
    user_type: SellerRole = SellerRole.UNKNOWN  # seller role, once the bot can tell (§V)
    listings: list[Listing] = field(default_factory=list)
    active_listing_id: str = ""
    role: str = "unknown"  # "seller", "buyer", "unknown"
    buyer_lead: BuyerLead | None = None
    # SRS-5.1zzzzzzz286: các bộ nhu cầu KHÁC của cùng khách (mua ở / đầu tư / tìm giùm con) — `buyer_lead` là bộ đang nói.
    nhu_cau_khac: list[BuyerLead] = field(default_factory=list)
    # Transient (not persisted): the structural basket ops applied on the latest turn, so the
    # reply layer can confirm exactly what happened. Reset each turn by _plan_and_apply.
    last_receipts: list[tuple] = field(default_factory=list)
    # The SELLER'S OWN price reference (from a price list they sent) — keyed by normalized mã lô.
    # PRIVATE to this seller; NOT shared, NOT auto-listed. Used to attach their price when they
    # explicitly rao a căn. (Sending a price list ≠ rao bán — the rổ is populated only on intent.)
    price_book: dict[str, dict] = field(default_factory=dict)
    # Transient (not persisted): a clarifying question AOND should append to its next reply when a
    # project name read from a doc looked AMBIGUOUS (a model name, or a near-miss to an existing
    # project) — the "nghi ngờ thì hỏi" rule. Set by import_price_list, consumed by the reply.
    pending_name_note: str = ""
    # Transient (not persisted): a DESTRUCTIVE basket op (clear / bỏ căn / chỉ giữ) the planner
    # proposed but has NOT applied — held until the seller CONFIRMS. Prevents a misread message
    # (e.g. garbled voice-to-text) from silently wiping the basket. Applied on confirm, dropped
    # on deny or when the seller moves on.
    pending_destructive: list[dict] = field(default_factory=list)
    # Transient (not persisted): khách vừa ĐỒNG Ý / KHÔNG ĐỒNG Ý bản tin nháp ở lượt này ("dong_y" / "khong_dong_y"), do lượt AI
    # lập thao tác đọc theo nghĩa và code kiểm trích dẫn (SRS-5.1zzzzzzz47). None = không phải câu duyệt.
    duyet_luot: str | None = None
    # Transient (SRS-5.1zzzzzzz544, audit ECC chat Zalo P0-2): id căn khách duyệt / không duyệt — chốt lúc AI quyết duyệt, TRƯỚC khi áp thao tác.
    # Thao tác cùng lượt có thể đổi căn đang nói ("ok đăng đi em, anh còn căn nữa…" mở căn mới); ghi duyệt theo căn đang nói cuối lượt từng
    # đặt dấu duyệt lên căn mới chưa ai xem bản nháp, căn vừa duyệt không lên web.
    duyet_can_id: str = ""
    # Transient: khách HỎI VỀ gì ở lượt này ("phi" / "uy_tin" / "link_web") và khách TỰ XƯNG gì ("em" / "anh" / "chi" /
    # "chu_co_bac", giữ qua các lượt) — lượt AI lập thao tác đọc theo nghĩa, code kiểm trích dẫn (SRS-5.1zzzzzzz54).
    hoi_ve_luot: str | None = None
    xung_ho: str | None = None
    # SRS-5.1zzzzzzz163: gợi ý xưng hô từ giới tính trên hồ sơ Zalo ("anh" nam / "chi" nữ), bridge gửi kèm mỗi tin. Chỉ dùng khi khách CHƯA
    # tự xưng (`xung_ho` trống) — lời khách tự nói luôn thắng. Lưu SQLite (SRS-5.1zzzzzzz440): tin chủ động của vòng nền (Image LQC, hỏi sau
    # đăng, nhắc) chạy khi khách không nhắn — bản trước chỉ giữ trong bộ nhớ, lõi khởi động lại là mất, tin nền gọi chủ "anh/chị".
    xung_ho_goi_y: str | None = None
    # SRS-5.1zzzzzzz490: gỡ trường `che_do_test` (SRS-195: không còn đường bật) và `so_luot_thong_tin` (khối "3 lượt đầu khen" gỡ ở SRS-207) —
    # không ai đọc. Hai cột SQLite cùng tên giữ lại để khỏi đổi lược đồ; `save` ghi giá trị rỗng.
    # Persisted (SRS-5.1zzzzzzz210, chủ dự án 26/10/2026: "1 số điện thoại nhận đầu vào kí gửi 1 số điện thoại nhận đầu ra tư vấn người mua"):
    # khách nhắn tới số Zalo NÀO — "" = số ký gửi (số cũ), SO_TU_VAN = số tư vấn người mua. Chỉ quyết vai MẶC ĐỊNH của lượt mơ hồ và số gửi tin
    # chủ động cho khách; khách nhắn nhầm số vẫn được trả lời đúng việc (`user_intent` của lượt thắng).
    so_nhan: str = ""
    # Persisted (SRS-5.1zzzzzzz331, ca thật 02/11): vai hiện tại được đặt trên số nào ("ky_gui" / SO_TU_VAN; None = chưa biết — dữ liệu cũ). Hội thoại
    # khoá theo NGƯỜI, không theo số: lượt mơ hồ ở số KHÁC số đặt vai thì vai về mặc định của số đang nhắn (ký gửi → bán, tư vấn → mua).
    so_vai: str | None = None
    tin_tra_loi: str = ""   # nội dung tin khách bấm "Trả lời" trên Zalo, chỉ của lượt đang chạy (SRS-5.1zzzzzzz270); không lưu
    # Persisted (SRS-5.1zzzzzzz216, 27/10/2026): NGƯỜI THẬT đang nói chuyện với khách tới mốc này (epoch giây) — admin gõ tay trên acc
    # clone (bridge `human_note`, trước đây lõi bỏ qua trường này và coi lời admin là lời khách) hoặc gửi từ /admin/tin-nhan. Chưa tới mốc
    # thì bot im (chỉ ghi lời khách vào CRM), như nút "giữ" nhưng tự hết sau NHUONG_SAN_GIAY.
    nhuong_san_den: float = 0.0
    # Transient (SRS-5.1zzzzzzz177): số lượt khách hỏi việc NGOÀI nhà đất khi chưa tỏ ý bán / mua — lần 2 đề nghị nối người.
    so_luot_ngoai_viec: int = 0
    # Transient (SRS-5.1zzzzzzz130): cụm khách nói làm bằng chứng cho ô vừa ghi (tin phụ trích xuất kèm câu khách trích).
    bc_luot: dict = field(default_factory=dict)
    bo_luot: list = field(default_factory=list)        # (ô, lý do) ô AI đề xuất mà code bỏ — tin phụ chế độ test nói "vì sao không nhớ"
    # Transient: điều lượt AI đọc được ở tin vừa nhắn, đã kiểm trích dẫn (SRS-5.1zzzzzzz55): "xin_xem_ban_ve", "cau_hoi_du_an",
    # "mo_ta_du_an" (True khi có), "xac_nhan_xoa" ("dong_y" / "tu_choi").
    y_luot: dict = field(default_factory=dict)
    # Transient (SRS-5.1zzzzzzz70): căn đang hiện khớp nhu cầu khách mua, và câu khách mua đang chờ người rao này trả lời —
    # nạp ở lượt lập thao tác để AI chỉ đúng mã căn / id câu.
    can_mua: list = field(default_factory=list)
    cau_hoi_cho: list = field(default_factory=list)
    # Transient (SRS-5.1zzzzzzz73): lời KHÁCH trong khung lượt lập thao tác vừa đọc — ô tin mới / đổi giá trị chỉ được ghi khi
    # cụm bằng chứng AI đưa nằm trong đây (không tính lời bot).
    loi_khach_luot: str = ""
    # Transient (SRS-5.1zzzzzzz86): ms từng khâu của lượt đang chạy (lập thao tác / trả lời / ghi kho) — server trả kèm để đo chỗ chậm.
    do_luot: dict = field(default_factory=dict)
    # Transient (SRS-5.1zzzzzzz461): tin này cách tin khách trước ≥ PHIEN_MOI_GIAY — khách mở lại cuộc chat.
    phien_moi: bool = False
    # Transient (SRS-5.1zzzzzzz74): ô bot hỏi ở lượt trả lời gần nhất — khách chưa trả lời thì lượt sau hỏi ý khác trước.
    o_vua_hoi: str | None = None
    # Transient (SRS-5.1zzzzzzz80): số lần khách lờ từng ô (bot hỏi, lượt sau ô vẫn trống) — đủ 2 thì để sau bản nháp.
    lo: dict = field(default_factory=dict)
    cum_vua_hoi: list = field(default_factory=list)   # các ô bot hỏi gộp ở lượt trả lời gần nhất
    # Transient (SRS-5.1zzzzzzz371): cuộc hội thoại công cụ của vòng agent gộp — bước 1 (ghi) cất ở `_lap_ke_hoach`, bước 2 (viết lời) dùng
    # tiếp ở chỗ viết lời người bán; mỗi lượt `_handle` làm mới. Không lưu.
    vong_gop: Any = None
    # Transient (SRS-5.1zzzzzzz380): cùng vai trò cho lượt NGƯỜI MUA (`agent_gop.mo_mua` → `agent_gop.viet_mua`). Không lưu.
    vong_mua: Any = None

    def __post_init__(self) -> None:
        if not self.listings:
            self.listings.append(Listing())
        if not self.active_listing_id or all(li.listing_id != self.active_listing_id for li in self.listings):
            self.active_listing_id = self.listings[0].listing_id

    @property
    def active(self) -> Listing:
        for li in self.listings:
            if li.listing_id == self.active_listing_id:
                return li
        if self.listings:
            self.active_listing_id = self.listings[-1].listing_id
            return self.listings[-1]
        li = Listing()
        self.listings.append(li)
        self.active_listing_id = li.listing_id
        return li

    @property
    def vai_phi(self) -> SellerRole:
        """Vai TÍNH PHÍ (SRS-5.1zzzzzzz240, chủ dự án 28/10 — OPEN-28 b, FR-160): từ tin BÁN thứ `TIN_BAN_LA_MOI_GIOI` trong rổ, người rao chính
        chủ / lướt sóng / chưa rõ vai tính phí như môi giới (0,5 %); tin cho thuê không đếm (phí thuê theo tháng tiền thuê, không theo vai).
        `user_type` (vai khách tự gọi tên) giữ nguyên — chỉ con số phí trôi theo số tin."""
        if self.user_type in (SellerRole.CHU_NHA, SellerRole.LUOT_SONG, SellerRole.UNKNOWN):
            ban = [li for li in self.listings
                   if not li.prop.is_rental and any(li.prop.fields.get(k) for k in ("ma_so_can", "dia_chi", "gia"))]
            if len(ban) >= TIN_BAN_LA_MOI_GIOI:
                return SellerRole.MOI_GIOI
        return self.user_type

    def new_listing(self) -> Listing:
        """Start a fresh listing and make it active (seller is listing another property)."""
        li = Listing(history_start=len(self.history))
        self.listings.append(li)
        self.active_listing_id = li.listing_id
        return li

    # --- backward-compat proxies to the active listing (engine/tests use these) ---
    @property
    def prop(self) -> Property:
        return self.active.prop

    @property
    def listing_id(self) -> str:
        return self.active.listing_id

    @property
    def listing_proposed(self) -> bool:
        return self.active.listing_proposed

    @listing_proposed.setter
    def listing_proposed(self, value: bool) -> None:
        self.active.listing_proposed = value

    def messages(self, limit: int = 30) -> list[Message]:
        # Only the ACTIVE listing's turns — so a new listing doesn't inherit the prior
        # one's address/details (the Zalo thread is shared, but each căn reads clean).
        # 20/10/2026 (SRS-5.1zzzzzzz81; chủ dự án "Bot nhớ 30, theo anh Luận"): 16 → 30 tin như MAX_HISTORY_TURNS bản anh Luận.
        turns = self.history[self.active.history_start:]
        if limit and len(turns) > limit:
            turns = turns[-limit:]
        return [Message(t.role, t.content) for t in turns]


class LoiTraLoi(RuntimeError):
    """Lượt trả lời không ra được lời gửi khách (model trả rỗng sau lượt gọi lại). Server bắt, gửi câu giữ chỗ và tự thử lại
    (SRS-5.1zzzzzzz82) — trước đó khách nhận "kết nối mạng vừa gián đoạn, nhắn lại giúp em"."""


def khoi_can_nguoi(conv: "Conversation") -> str:
    """Khối lệnh khi lượt AI lập thao tác đọc được khách XIN gặp người thật (SRS-5.1zzzzzzz82). Server bật `needs_human` và xếp tin
    báo admin ở cùng lượt, nên lời "đã báo" là thật; không hứa giờ cụ thể. Câu pháp lý nhạy cảm đi cùng đường báo nhưng lời dặn ở
    `khoi_phap_ly` (SRS-5.1zzzzzzz176)."""
    if not conv.y_luot.get("can_nguoi_that") or conv.y_luot.get("phap_ly_nhay_cam") or conv.y_luot.get("bao_admin_he_thong"):
        return ""   # SRS-5.1zzzzzzz253: hệ thống tự nhờ admin (phường, câu dự án) — khách không xin gặp người, không hứa "sẽ nhắn khách"
    if conv.y_luot.get("cdt_bao_admin"):   # SRS-5.1zzzzzzz240: người rao là chủ đầu tư (OPEN-21 a)
        return (
            "\n\n=== ƯU TIÊN LƯỢT NÀY — NGƯỜI RAO LÀ CHỦ ĐẦU TƯ (hệ thống ĐÃ BÁO bộ phận hợp tác dự án): ===\n"
            "Phí với chủ đầu tư là thoả thuận riêng nên không có con số % để nêu. Việc lượt này: báo em đã chuyển bộ phận hợp tác dự án, "
            "anh/chị phụ trách sẽ liên hệ sớm qua Zalo này; rồi tiếp chuyện dự án / căn như thường.\n"
        )
    return (
        "\n\n=== ƯU TIÊN LƯỢT NÀY — KHÁCH XIN GẶP NGƯỜI THẬT (hệ thống đã đọc, ĐÃ BÁO người phụ trách): ===\n"
        "Việc lượt này: báo em đã báo anh/chị phụ trách, anh/chị ấy sẽ nhắn khách sớm qua Zalo này; trong lúc chờ khách cần gì em vẫn lo được. "
        "Lượt này không hỏi thông tin căn.\n"
    )


# SRS-5.1zzzzzzz256 (bắn thử ban-thu-mua 28/10 16:21: khách mua "Căn #… anh thấy được đó em. Chiều thứ 7 này 3h anh qua xem nhà được không, mà
# nhà này sổ hồng riêng không em?" → lượt lập thao tác trả `update phap_ly_hoan_cong` của phía BÁN, khối "mua" trống — không ghi quan tâm, hẹn
# xem, câu hỏi chủ nhà): prompt lập thao tác không nói người nhắn đang là khách mua. Đây là DỮ KIỆN hệ thống (vai các lượt trước), không đoán ý.
KHOI_VAI_MUA_LAP_VIEC = (
    "\nVAI NGƯỜI NHẮN (hệ thống, từ các lượt trước): KHÁCH TÌM MUA / THUÊ. Câu khách hỏi về một căn đang rao (pháp lý, sổ, hướng, hẻm…), "
    "khách chọn căn, hẹn đi xem → khối \"mua\" (ma_can, quan_tam, hen_xem, hoi_chu_nha…), KHÔNG phải ô tin rao. Chỉ tạo thao tác "
    "add / update căn rao khi khách NÓI RÕ muốn bán / cho thuê căn của chính mình.\n")


def khoi_ngoai_viec(conv: "Conversation") -> str:
    """Khách hỏi việc ngoài nhà đất khi chưa tỏ ý bán / mua (SRS-5.1zzzzzzz177): lần 1 nói thật không nắm + hỏi có cần bán / mua không;
    từ lần 2 thôi hỏi về nhà đất, đề nghị nối người phụ trách (hỏi khách có muốn không — không tự báo)."""
    n = conv.y_luot.get("ngoai_viec")
    if not n:
        return ""
    if n == 1:
        return ("\n\n=== ƯU TIÊN LƯỢT NÀY — KHÁCH HỎI VIỆC NGOÀI NHÀ ĐẤT (chưa tỏ ý bán / mua): ===\n"
                "Em không nắm việc đó. Việc lượt này: nói thật ngắn là em không nắm, rồi hỏi khách có cần gửi bán"
                + (", cho thuê hay tìm mua" if conv.so_nhan == SO_TU_VAN else " hay cho thuê") + " nhà đất không.\n")
    return (f"\n\n=== ƯU TIÊN LƯỢT NÀY — KHÁCH HỎI LẠI VIỆC NGOÀI NHÀ ĐẤT (lần thứ {n}): ===\n"
            "Bên em chỉ nhận gửi bán / cho thuê / tìm mua nhà đất, và chưa báo ai việc này. Việc lượt này: nói việc này em chưa nắm, rồi hỏi "
            "khách có muốn em nối anh/chị phụ trách để hỏi giúp không.\n")


def khoi_phap_ly(conv: "Conversation", can: dict | None = None, co_cong_cu: bool = True) -> str:
    """Khối pháp lý của lượt (SRS-5.1zzzzzzz176). `can` (SRS-5.1zzzzzzz179 mục 3): căn khách đang nói tới ở vai mua — có giá thì kho pháp lý
    nối dòng số thuế phí tính sẵn theo giá căn."""
    gia = can.get("price_vnd") if isinstance(can, dict) else None
    k = phap_ly.khoi_luot(conv.y_luot.get("hoi_phap_ly"), bool(conv.y_luot.get("phap_ly_nhay_cam")),
                          gia_can=float(gia) if isinstance(gia, (int, float)) and gia > 0 else None,
                          ma_can=str(can.get("code")) if isinstance(can, dict) and can.get("code") else None,
                          dieu=conv.y_luot.get("dieu_luat"), ten_can=can.get("_ten") if isinstance(can, dict) else None,
                          co_cong_cu=co_cong_cu)
    # SRS-5.1zzzzzzz213 (khách ảo 26/10: đang "cháu / cô" bỗng "em chưa có thông tin chắc chắn" khi trả lời pháp lý — tư liệu kho viết "em").
    return k + ("\nTư liệu trên viết giọng chung; câu trả lời xưng hô theo khối xưng hô của lượt.\n" if k else "")


@dataclass
class TurnResult:
    reply: str
    assistant_name: str
    captured: list[str]        # field slugs newly captured this turn
    next_field: str | None     # what the AI chose to ask about
    user_type: str             # seller role: chu_nha/luot_song/moi_gioi/san/chu_dau_tu/unknown
    is_listing_post: bool      # True when the reply is a full listing ad, not a chat turn
    completeness: float        # 0..1
    property_score: float      # 0..100
    user_score: float          # 0..100
    tier: str
    can_nguoi_that: str | None = None   # cụm khách xin gặp người thật (đã kiểm trích dẫn) → server báo admin (SRS-5.1zzzzzzz82)
    # Thả tim lên tin khách vừa nhắn (SRS-5.1zzzzzzz163): lời chào, đồng ý duyệt tin, "ok", hoặc tin vừa cho địa chỉ → bridge gọi addReaction.
    tha_tim: bool = False
    # Chấm sao cho AI (SRS-5.1zzzzzzz104): lượt này vừa gửi câu xin chấm sao / khách vừa chấm (sao, cụm trích) → server ghi kho.
    xin_danh_gia: bool = False
    danh_gia: tuple[int, str] | None = None
    role: str = "seller"       # "seller" hoặc "buyer"
    lead: BuyerLead | None = None
    # Khách mua xin ảnh (SRS-5.1zzzzzzz169): mã căn cần gửi ảnh ngay cả khi lời bot không dán link / ảnh đã gửi trong 24 giờ.
    xin_anh: list[str] = field(default_factory=list)
    # Ảnh bản vẽ / mặt bằng mẫu nhà (link công khai) khách vừa xin — bridge gửi kèm sau chữ (SRS-5.1zzzzzzz249).
    ban_ve: list[str] = field(default_factory=list)
    # Tin phụ "$$$$$ Đã trích xuất…" (công tắc `AIOI_DONG_TRICH_XUAT`, SRS-5.1zzzzzzz252) — server gửi TRƯỚC lời bot, KHÔNG vào lịch sử / CRM.
    chu_thich: str = ""


class ConversationStore(ABC):
    """Persist a seller's listing/conversation so it survives restarts and is reused
    later (same role as the project store; the listing tier of the Store layer)."""

    @abstractmethod
    def load(self, user_key: str) -> Conversation | None: ...

    @abstractmethod
    def save(self, conv: Conversation) -> None: ...

    def reset(self, user_key: str) -> None: ...


class SqliteConversationStore(ConversationStore):
    """Persist a seller and their BASKET of listings. Two tables: `conversations`
    (seller-level: role, history, active listing) and `listings` (one row per property,
    keyed by `listing_id`, with `user_key` linking back). A seller has 1..n listings."""

    def __init__(self, path: str = "aioi.db"):
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS conversations ("
            "user_key TEXT PRIMARY KEY, user_type TEXT, last_ai_at REAL, "
            "active_listing_id TEXT, history_json TEXT, "
            "price_book_json TEXT NOT NULL DEFAULT '{}', "
            "role TEXT NOT NULL DEFAULT 'unknown', "
            "active_lead_id TEXT NOT NULL DEFAULT '', "
            "xung_ho TEXT NOT NULL DEFAULT '', "
            "che_do_test TEXT NOT NULL DEFAULT '', "
            "so_luot_thong_tin TEXT NOT NULL DEFAULT '0', "
            "so_nhan TEXT NOT NULL DEFAULT '', "
            "nhuong_san_den TEXT NOT NULL DEFAULT '')"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS listings ("
            "listing_id TEXT PRIMARY KEY, user_key TEXT NOT NULL, loai_hinh TEXT, "
            "is_rental INTEGER, du_an TEXT, listing_proposed INTEGER, "
            "history_start INTEGER, status TEXT, fields_json TEXT, "
            "media_json TEXT NOT NULL DEFAULT '[]')"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS buyer_leads ("
            "lead_id TEXT PRIMARY KEY, user_key TEXT NOT NULL, loai_giao_dich TEXT, "
            "loai_bds TEXT, ngan_sach TEXT, khu_vuc TEXT, so_phong_ngu TEXT, "
            "yeu_cau_xe_hoi TEXT, huong TEXT, muc_dich TEXT, tien_do_mua TEXT, "
            "vay_ngan_hang TEXT, stage TEXT, notes TEXT, fields_json TEXT, "
            "updated_at REAL)"
        )
        for table, col, default in (
            ("listings", "media_json", "'[]'"),
            ("conversations", "price_book_json", "'{}'"),
            ("conversations", "role", "'unknown'"),
            ("conversations", "active_lead_id", "''"),
            ("conversations", "xung_ho", "''"),   # SRS-5.1zzzzzzz76: khách tự xưng gì, giữ qua khởi động lại
            ("conversations", "che_do_test", "''"),   # cột cũ chế độ test (SRS-195: không còn bật)
            ("conversations", "so_luot_thong_tin", "'0'"),   # cột cũ (SRS-131), trường đã gỡ ở SRS-490
            ("conversations", "so_nhan", "''"),   # SRS-5.1zzzzzzz210: khách nhắn số ký gửi ("") hay số tư vấn
            ("conversations", "so_vai", "''"),   # SRS-5.1zzzzzzz331: vai đặt trên số nào ('' = chưa biết)
            ("conversations", "nhuong_san_den", "''"),   # SRS-5.1zzzzzzz216: người thật đang nói tới lúc nào (epoch giây)
            ("conversations", "xung_ho_goi_y", "''"),   # SRS-5.1zzzzzzz440: gợi ý xưng hô theo hồ sơ Zalo, giữ qua khởi động lại
        ):
            try:  # migrate older tables that predate this column
                self._conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN {col} TEXT NOT NULL DEFAULT {default}")
            except sqlite3.OperationalError:
                pass  # column already exists
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_listings_user ON listings(user_key)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_buyer_leads_user ON buyer_leads(user_key)")
        self._conn.commit()

    def save(self, conv: Conversation) -> None:
        active_lead_id = conv.buyer_lead.lead_id if conv.buyer_lead else ""
        self._conn.execute(
            "INSERT INTO conversations(user_key, user_type, last_ai_at, active_listing_id, "
            "history_json, price_book_json, role, active_lead_id, xung_ho, che_do_test, so_luot_thong_tin, so_nhan, nhuong_san_den, so_vai, "
            "xung_ho_goi_y) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(user_key) DO UPDATE SET "
            "user_type=excluded.user_type, last_ai_at=excluded.last_ai_at, "
            "active_listing_id=excluded.active_listing_id, history_json=excluded.history_json, "
            "price_book_json=excluded.price_book_json, role=excluded.role, "
            "active_lead_id=excluded.active_lead_id, xung_ho=excluded.xung_ho, che_do_test=excluded.che_do_test, "
            "so_luot_thong_tin=excluded.so_luot_thong_tin, so_nhan=excluded.so_nhan, nhuong_san_den=excluded.nhuong_san_den, so_vai=excluded.so_vai, "
            "xung_ho_goi_y=excluded.xung_ho_goi_y",
            (
                conv.user_key,
                conv.user_type.value,
                conv.last_ai_at,
                conv.active_listing_id,
                json.dumps([t.__dict__ for t in conv.history], ensure_ascii=False),
                json.dumps(conv.price_book, ensure_ascii=False),
                conv.role,
                active_lead_id,
                conv.xung_ho or "",
                "",    # cột cũ che_do_test (SRS-490)
                "0",   # cột cũ so_luot_thong_tin (SRS-490)
                conv.so_nhan or "",
                str(conv.nhuong_san_den or 0) if conv.nhuong_san_den else "",
                conv.so_vai or "",
                conv.xung_ho_goi_y or "",
            ),
        )
        for bl in ([conv.buyer_lead] if conv.buyer_lead is not None else []) + list(conv.nhu_cau_khac):
            self._conn.execute(
                "INSERT INTO buyer_leads(lead_id, user_key, loai_giao_dich, loai_bds, ngan_sach, "
                "khu_vuc, so_phong_ngu, yeu_cau_xe_hoi, huong, muc_dich, tien_do_mua, vay_ngan_hang, "
                "stage, notes, fields_json, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(lead_id) DO UPDATE SET loai_giao_dich=excluded.loai_giao_dich, "
                "loai_bds=excluded.loai_bds, ngan_sach=excluded.ngan_sach, khu_vuc=excluded.khu_vuc, "
                "so_phong_ngu=excluded.so_phong_ngu, yeu_cau_xe_hoi=excluded.yeu_cau_xe_hoi, "
                "huong=excluded.huong, muc_dich=excluded.muc_dich, tien_do_mua=excluded.tien_do_mua, "
                "vay_ngan_hang=excluded.vay_ngan_hang, stage=excluded.stage, notes=excluded.notes, "
                "fields_json=excluded.fields_json, updated_at=excluded.updated_at",
                (
                    bl.lead_id,
                    conv.user_key,
                    bl.loai_giao_dich,
                    bl.loai_bds,
                    bl.ngan_sach,
                    bl.khu_vuc,
                    bl.so_phong_ngu,
                    bl.yeu_cau_xe_hoi,
                    bl.huong,
                    bl.muc_dich,
                    bl.tien_do_mua,
                    bl.vay_ngan_hang,
                    bl.stage,
                    bl.notes,
                    json.dumps(bl.fields, ensure_ascii=False),
                    bl.updated_at,
                ),
            )
        for li in conv.listings:
            self._conn.execute(
                "INSERT INTO listings(listing_id, user_key, loai_hinh, is_rental, du_an, "
                "listing_proposed, history_start, status, fields_json, media_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(listing_id) DO UPDATE SET user_key=excluded.user_key, loai_hinh=excluded.loai_hinh, "
                "is_rental=excluded.is_rental, du_an=excluded.du_an, "
                "listing_proposed=excluded.listing_proposed, history_start=excluded.history_start, "
                "status=excluded.status, fields_json=excluded.fields_json, "
                "media_json=excluded.media_json",
                (
                    li.listing_id,
                    conv.user_key,
                    li.prop.loai_hinh,
                    int(li.prop.is_rental),
                    li.prop.fields.get("du_an"),  # denormalized for query/inheritance
                    int(li.listing_proposed),
                    li.history_start,
                    li.status,
                    json.dumps(li.prop.fields, ensure_ascii=False),
                    json.dumps(li.media, ensure_ascii=False),
                ),
            )
        # Reconcile: drop rows for listings the seller REMOVED from the basket (e.g. "chỉ
        # giữ căn 23, 24") — otherwise a pruned căn would linger in the DB after restart.
        keep_ids = [li.listing_id for li in conv.listings]
        placeholders = ",".join("?" * len(keep_ids)) or "''"
        self._conn.execute(
            f"DELETE FROM listings WHERE user_key=? AND listing_id NOT IN ({placeholders})",
            (conv.user_key, *keep_ids),
        )
        self._conn.commit()

    def load(self, user_key: str) -> Conversation | None:
        row = self._conn.execute(
            "SELECT user_type, last_ai_at, active_listing_id, history_json, price_book_json, "
            "role, active_lead_id, xung_ho, che_do_test, so_luot_thong_tin, so_nhan, nhuong_san_den, so_vai, xung_ho_goi_y "
            "FROM conversations WHERE user_key=?",
            (user_key,),
        ).fetchone()
        if row is None:
            return None
        lrows = self._conn.execute(
            "SELECT listing_id, loai_hinh, is_rental, listing_proposed, history_start, "
            "status, fields_json, media_json FROM listings WHERE user_key=?",
            (user_key,),
        ).fetchall()
        listings = [
            Listing(
                listing_id=r[0],
                prop=Property(loai_hinh=r[1], is_rental=bool(r[2]), fields=json.loads(r[6])),
                listing_proposed=bool(r[3]),
                history_start=r[4] or 0,
                status=r[5] or "đang bán",
                media=json.loads(r[7]) if r[7] else [],
            )
            for r in lrows
        ]
        history = [Turn(**d) for d in json.loads(row[3])]
        lead = None
        if len(row) > 6 and row[6]:
            lrow = self._conn.execute(
                "SELECT lead_id, loai_giao_dich, loai_bds, ngan_sach, khu_vuc, so_phong_ngu, "
                "yeu_cau_xe_hoi, huong, muc_dich, tien_do_mua, vay_ngan_hang, stage, notes, "
                "fields_json, updated_at FROM buyer_leads WHERE lead_id=?",
                (row[6],),
            ).fetchone()
            if lrow:
                lead = BuyerLead(
                    lead_id=lrow[0],
                    user_key=user_key,
                    loai_giao_dich=lrow[1] or "mua",
                    loai_bds=lrow[2],
                    ngan_sach=lrow[3],
                    khu_vuc=lrow[4],
                    so_phong_ngu=lrow[5],
                    yeu_cau_xe_hoi=lrow[6],
                    huong=lrow[7],
                    muc_dich=lrow[8],
                    tien_do_mua=lrow[9],
                    vay_ngan_hang=lrow[10],
                    stage=lrow[11] or "discovery",
                    notes=lrow[12] or "",
                    fields=json.loads(lrow[13]) if lrow[13] else {},
                    updated_at=lrow[14] or 0.0,
                )
        khac: list[BuyerLead] = []
        if lead is not None:   # SRS-5.1zzzzzzz286: các bộ nhu cầu đã cất của cùng khách
            for r in self._conn.execute(
                "SELECT lead_id, loai_giao_dich, loai_bds, ngan_sach, khu_vuc, so_phong_ngu, yeu_cau_xe_hoi, huong, muc_dich, tien_do_mua, "
                "vay_ngan_hang, stage, notes, fields_json, updated_at FROM buyer_leads WHERE user_key=? AND lead_id<>? ORDER BY updated_at DESC",
                (user_key, lead.lead_id),
            ).fetchall():
                khac.append(BuyerLead(lead_id=r[0], user_key=user_key, loai_giao_dich=r[1] or "mua", loai_bds=r[2], ngan_sach=r[3], khu_vuc=r[4],
                                      so_phong_ngu=r[5], yeu_cau_xe_hoi=r[6], huong=r[7], muc_dich=r[8], tien_do_mua=r[9], vay_ngan_hang=r[10],
                                      stage=r[11] or "discovery", notes=r[12] or "", fields=json.loads(r[13]) if r[13] else {},
                                      updated_at=r[14] or 0.0))

        return Conversation(
            user_key=user_key,
            assistant=assign_assistant(user_key),  # deterministic — recompute, don't store
            history=history,
            last_ai_at=row[1],
            user_type=SellerRole(row[0]),
            listings=listings,
            active_listing_id=row[2],
            price_book=json.loads(row[4]) if row[4] else {},  # the seller's uploaded prices survive restart
            role=row[5] if len(row) > 5 and row[5] else "unknown",
            buyer_lead=lead,
            nhu_cau_khac=khac,
            xung_ho=row[7] or None,
            so_nhan=(row[10] or "") if len(row) > 10 else "",
            nhuong_san_den=float(row[11]) if len(row) > 11 and row[11] else 0.0,
            so_vai=(row[12] or None) if len(row) > 12 else None,
            xung_ho_goi_y=(row[13] or None) if len(row) > 13 else None,
        )

    def reset(self, user_key: str) -> None:
        self._conn.execute("DELETE FROM listings WHERE user_key=?", (user_key,))
        self._conn.execute("DELETE FROM buyer_leads WHERE user_key=?", (user_key,))
        self._conn.execute("DELETE FROM conversations WHERE user_key=?", (user_key,))
        self._conn.commit()


# Ô địa chỉ: lượt khách vừa cho một trong các ô này thì bot thả tim lên tin đó (SRS-5.1zzzzzzz163).
CAC_O_DIA_CHI = frozenset({"dia_chi", "duong"})


def _detect_customer_pronoun(conv: Conversation) -> str:
    """Khách tự xưng gì: "em" / "anh" / "chi" / "elder" / "unknown". Do lượt AI lập thao tác đọc theo nghĩa (`xung_ho`, code kiểm
    trích dẫn trong lời khách) — không dò từ khoá (SRS-5.1zzzzzzz54; bản trước regex "em gửi|nhà em…" nhầm cả chữ "em" khách
    dùng để GỌI bot)."""
    goc, _, chu = (conv.xung_ho or conv.xung_ho_goi_y or "").partition(":")
    if goc == "chu_co_bac" and chu:   # SRS-5.1zzzzzzz233: khách tự xưng đúng chữ nào (chú / cô / bác…) — câu mẫu gọi đúng chữ đó
        return f"elder:{chu}"
    return {"em": "em", "anh": "anh", "chi": "chi", "chau": "chau", "chu_co_bac": "elder"}.get(goc, "unknown")


# SRS-5.1zzzzzzz245: mã xưng hô từ giá trị AI trả (đã bỏ dấu) — mã đúng giữ nguyên, chữ thường quy về mã. Chỉ đọc đầu ra AI.
_MA_XUNG_HO = {"em": "em", "e": "em", "anh": "anh", "a": "anh", "chi": "chi", "c": "chi", "chau": "chau", "con": "chau",
               **{c: "chu_co_bac" for c in ("chu_co_bac", "chu", "co", "bac", "di", "cau", "mo", "thim", "ong", "ba")}}


def _xung_ho_doan(conv: Conversation) -> bool:
    """Cách gọi khách lượt này chỉ là ĐOÁN từ giới tính hồ sơ Zalo (khách chưa tự xưng) — SRS-5.1zzzzzzz245."""
    return not conv.xung_ho and bool(conv.xung_ho_goi_y)


# Chữ người lớn tuổi TỰ XƯNG (có dấu — "co" / "ba" bỏ dấu trùng "có" / số ba). Khách GỌI bot là con / cháu thì không có chữ nào ở đây.
_CHU_LON_TUOI = ("chú", "cô", "bác", "dì", "cậu", "mợ", "thím", "ông", "bà")


def _chu_lon_tuoi(trich: str | None) -> str | None:
    tu = re.findall(r"\w+", str(trich or "").lower())
    return next((t for t in tu if t in _CHU_LON_TUOI), None)


@contextmanager
def _do(conv: "Conversation", khau: str):
    """Cộng thời gian (ms) của một khâu vào `conv.do_luot` — chỉ con số, không dữ liệu khách (SRS-5.1zzzzzzz86)."""
    t = time.perf_counter()
    try:
        yield
    finally:
        conv.do_luot[khau] = conv.do_luot.get(khau, 0) + int((time.perf_counter() - t) * 1000)


def _so_trong(x: str | None) -> set[str]:
    return {n.replace(",", ".") for n in re.findall(r"\d+(?:[.,]\d+)?", re.sub(r"(?i)m\s*[2²]", "m", str(x or "")))}


def _lo_thong_tin_rieng(reply: str, prop: Property) -> list[str]:
    """Ô riêng của chủ (schema.O_NOI_BO — lý do bán, người đứng tên, giờ xem, chìa khoá) mà giá trị khách nói nằm NGUYÊN VĂN trong bản
    tin 📋 (SRS-5.1zzzzzzz116). So chuỗi giá trị đã ghi, không đoán ý; giá trị quá ngắn (< 6 ký tự) bỏ qua cho khỏi trùng tình cờ."""
    if "📋" not in reply:
        return []
    thap = reply.lower()
    return [k for k in sorted(O_NOI_BO) if len((prop.fields.get(k) or "").strip()) >= 6
            and prop.fields[k].strip().lower() in thap]


# ── Sự thật của căn trên bản tin (SRS-5.1zzzzzzz320, chủ dự án 02/11: KHÔNG dùng từ khoá trên lời khách để quyết ý) ─────────────────────────
# AI đọc theo NGHĨA ra trạng thái (prompts.SU_THAT_CAN, TIEN_ICH_GAN) kèm cụm trích; engine ghi ô nội bộ "_<khoá>" khi cụm trích có trong lời khách.
# Lưới bản tin chỉ đối chiếu chữ của BẢN TIN với các ô đó + vai: chưa rõ / AI hỏng → bản tin không được khẳng định. Thay ba lưới hẻm / tiện ích /
# pháp lý-vai cũ (SRS-155 / 208 / 233), vốn lấy bằng chứng bằng từ khoá trên lời khách nên "không phải mặt tiền", "chưa có sổ hồng", "cho em hỏi"
# (khớp "chợ"), "thị trường" (khớp "trường") đều lọt.

# SRS-5.1zzzzzzz530 (audit luồng rao bán 20/11): cổng cụm trích chỉ kiểm cụm CÓ trong lời khách, không kiểm cụm đó NÓI điều được ghi —
# flash-lite ghi "sổ hồng" → so_hong_rieng (kịch bản B, H: cột legal_status thành sổ riêng), "Bán nhà Nguyễn Trãi Q5" → mat_tien (H: bản tin
# + cột access_type thành mặt tiền), "chính chủ nha" vào ô sổ đỏ (E). Bản đầu của sửa này dùng TỪ KHOÁ để bác AI — sai luật chủ dự án
# (CLAUDE.md §4.8: "đưa quyết định cho AI … từ khoá chỉ là lưới đỡ"; chủ dự án 20/11: "đừng bảo là đúng từ khóa mới tính"): "sổ một mình tôi
# đứng tên", "nhà nằm ngay đường lớn, không phải hẻm" bị hạ. Nay: từ khoá CHỈ XÁC NHẬN NHANH (có dấu hiệu rõ → nhận, khỏi gọi thêm model);
# không có → HỎI LẠI AI theo nghĩa lời khách (một lần gọi nhỏ, chỉ khi mã rủi ro vừa được ghi mà thiếu dấu hiệu). AI nói không → mã trung
# tính; lượt hỏi AI hỏng → giữ quyết định ban đầu của AI (code không tự bác).
_DAU_HIEU_NGHIA: dict[tuple[str, str], tuple[re.Pattern, str, str]] = {
    ("phap_ly_trang_thai", "so_hong_rieng"): (
        re.compile(r"rieng|\bshr\b"), "so_hong",
        "Khách có nói rõ sổ của căn là sổ RIÊNG (một người, hoặc hai vợ chồng, đứng tên; không chung với ai) không? Chỉ nói \"có sổ hồng\" / "
        "\"sổ đỏ\" mà không nói riêng hay chung thì là KHÔNG."),
    ("phap_ly_trang_thai", "so_hong_chung"): (
        re.compile(r"so chung|\bshc\b|dong so huu|thua ke"), "so_hong",
        "Khách có nói rõ sổ là sổ CHUNG — nhiều người cùng đứng tên, đồng sở hữu, thừa kế chưa chia, chưa tách thửa — không?"),
    ("duong_vao", "mat_tien"): (
        re.compile(r"mat tien|\bmt\b|\bmtkd\b"), "chua_ro",
        "Khách có nói rõ căn nằm MẶT TIỀN đường (ngay mặt đường / mặt phố, không phải trong hẻm) không? Chỉ nêu tên đường thì là KHÔNG."),
    ("duong_vao", "hem_xe_hoi"): (
        re.compile(r"xe hoi|o to|\bhxh\b"), "chua_ro",
        "Khách có nói rõ ô tô / xe hơi vào TỚI nhà được không? Chỉ nói độ rộng hẻm thì là KHÔNG."),
}
# SRS-5.1zzzzzzz565: mã CHUNG đọc ở lượt sau ("hẻm 5m", "có sổ hồng") không được đè mã CỤ THỂ khách đã nói ("hẻm xe hơi", "sổ hồng riêng") —
# nói thêm một ý không phải đính chính. (ô, mã đã ghi, mã vừa đọc) → câu hỏi AI: khách có thật sự đính chính không. Không / hỏi hỏng → giữ mã cụ thể.
_LUI_MA_CHUNG: dict[tuple[str, str, str], str] = {
    ("duong_vao", "hem_xe_hoi", "hem"):
        "Khách có nói ô tô / xe hơi KHÔNG vào tới nhà được (đính chính lời đã nói trước) không? Chỉ nói thêm bề rộng hẻm thì là KHÔNG.",
    ("phap_ly_trang_thai", "so_hong_rieng", "so_hong"):
        "Khách có nói sổ KHÔNG phải sổ riêng (đính chính lời đã nói trước) không? Chỉ nhắc lại là có sổ thì là KHÔNG.",
    ("phap_ly_trang_thai", "so_hong_chung", "so_hong"):
        "Khách có nói sổ KHÔNG phải sổ chung (đính chính lời đã nói trước) không? Chỉ nhắc lại là có sổ thì là KHÔNG.",
}
_HOI_O_PHAP_LY = ("Cụm khách nói có phải là thông tin về GIẤY TỜ pháp lý của căn (sổ hồng, sổ đỏ, hợp đồng mua bán, giấy tay, vi bằng, hoàn "
                  "công, thổ cư…) không? Nói mình là chủ nhà / chính chủ thì là KHÔNG.")
# SRS-5.1zzzzzzz543 (audit ECC P2-8): SRS-530 ghi `\b` thành ký tự BACKSPACE (0x08) ở dòng này và bốn regex trên — `so` / `shr` / `shc` /
# `mt` / `mtkd` / `hxh` không bao giờ khớp (chỉ đi đường AI, tốn thêm lượt gọi). Nay ranh giới từ thật. Chữ "sổ" đứng riêng chỉ nhận khi CÓ DẤU:
# bỏ dấu thì "sổ" = "số" (audit: `so` trần mà khớp thì "chính chủ, số nhà 12" lọt ô pháp lý không qua AI). Không khớp thì AI đọc nghĩa
# quyết như cũ — từ khoá chỉ xác nhận nhanh, không bác (CLAUDE.md §4.8).
_DAU_HIEU_PHAP_LY = re.compile(r"\b(?:so hong|so do|giay|hdmb|hop dong|vi bang|hoan cong|tho cu|phap ly|shr|shc)\b")
_CHU_SO_CO_DAU = re.compile(r"(?<!\w)sổ(?!\w)")


def _co_dau_hieu_phap_ly(cum: str) -> bool:
    return bool(_DAU_HIEU_PHAP_LY.search(bo_dau(cum).lower()) or _CHU_SO_CO_DAU.search(cum.lower()))

# Hàm AI xác nhận nghĩa của lượt đang chạy (Engine._ai_xac_nhan_nghia) — đặt ở đầu `_handle`, mỗi lượt một luồng.
_XAC_NHAN_NGHIA: contextvars.ContextVar = contextvars.ContextVar("xac_nhan_nghia", default=None)
# SRS-5.1zzzzzzz541 (audit ECC P1-10): số tệp lưu kho hụt trong lượt ảnh đang chạy — `_upload_media` cộng, `_cap_note` báo khách rồi xoá;
# đặt lại 0 ở đầu `handle_media_batch` (luồng của threadpool dùng lại giữa các khách).
_ANH_HUT_LUOT: contextvars.ContextVar[int] = contextvars.ContextVar("anh_hut_luot", default=0)


def _ai_dong_y(cau_hoi: str, trich: str | None, conv: "Conversation") -> bool | None:
    """Hỏi AI theo nghĩa: True / False, hoặc None khi không hỏi được (không có hàm, lỗi) — người gọi giữ quyết định ban đầu của AI."""
    hoi = _XAC_NHAN_NGHIA.get()
    if hoi is None:
        return None
    bot = next((x.content for x in reversed(conv.history[:-1]) if x.role == "assistant" and x.content), "")
    khach = [x.content for x in conv.history[-6:] if x.role == "user" and x.content and not x.content.startswith(DAU_TA_ANH_CHUP)]
    try:
        return hoi(cau_hoi, str(trich or ""), str(bot)[-400:], [k[:300] for k in khach[-3:]])
    except Exception as e:  # noqa: BLE001
        log.warning("AI xác nhận nghĩa lỗi (%s) — giữ quyết định ban đầu", type(e).__name__)
        return None


def _ha_ma_thieu_dau_hieu(conv: "Conversation", khoa: str, v: str, trich: str | None) -> str:
    """Mã sau khi đỡ lưới nghĩa (xem _DAU_HIEU_NGHIA): từ khoá xác nhận → giữ; không → AI quyết; AI hỏng → giữ `v`."""
    luat = _DAU_HIEU_NGHIA.get((khoa, v))
    if luat is None or conv.prop.fields.get(f"_{khoa}") == v:   # mã đã ghi từ lượt trước thì khỏi hỏi lại
        return v
    mau, ha, cau_hoi = luat
    if mau.search(bo_dau(str(trich or "")).lower()):
        return v
    dong_y = _ai_dong_y(cau_hoi, trich, conv)
    if dong_y is False:
        log.warning("Sự thật căn %s=%s hạ về %s: AI xác nhận lại thấy khách chưa nói rõ", khoa, v, ha)
        return ha
    return v


def _ghi_su_that_can(conv: "Conversation", plan: dict, loi_khach: list[str]) -> None:
    """Ghi trạng thái AI trả vào ô nội bộ của căn đang nói khi cụm trích có trong lời khách gần đây. "chua_ro" / trống không xoá giá trị đã có
    (AI có thể chỉ không nhắc lại); giá trị mới có bằng chứng thì thay (khách đính chính)."""
    for khoa, gia_tri, _ in SU_THAT_CAN:
        v = plan.get(khoa)
        if v in gia_tri and v != "chua_ro":
            v = _ha_ma_thieu_dau_hieu(conv, khoa, v, plan.get(f"{khoa}_trich_dan"))
        if v in gia_tri and v != "chua_ro" and not _vai_co_bang_chung(plan.get(f"{khoa}_trich_dan"), loi_khach):
            log.warning("Sự thật căn %s=%s bị bỏ: cụm trích %s", khoa, v, "không có trong lời khách" if plan.get(f"{khoa}_trich_dan") else "trống")
        if v in gia_tri and v != "chua_ro" and _vai_co_bang_chung(plan.get(f"{khoa}_trich_dan"), loi_khach):
            if khoa == "phap_ly_trang_thai" and v == "mo_ho" and loai_phap_ly(conv.prop.fields) is not None:
                continue   # đã biết loại giấy (khách nói / ảnh sổ) thì câu chung chung sau không hạ xuống mơ hồ
            lui = _LUI_MA_CHUNG.get((khoa, conv.prop.fields.get(f"_{khoa}") or "", v))
            if lui and _ai_dong_y(lui, plan.get(f"{khoa}_trich_dan"), conv) is not True:
                log.warning("Sự thật căn %s giữ %s, không lùi về %s", khoa, conv.prop.fields[f"_{khoa}"], v)
                continue
            conv.prop.fields[f"_{khoa}"] = v
            if khoa == "duong_vao" and not conv.prop.fields.get("lo_gioi_hem"):
                # SRS-5.1zzzzzzz484: ô tin đường vào theo ĐÚNG điều AI đọc (một nguồn) — thay luật từ khoá "địa chỉ có dấu /" của schema.
                conv.prop.fields["lo_gioi_hem"] = NHAN_DUONG_VAO[v]
                conv.prop.hoan.discard("lo_gioi_hem")
            if khoa == "phap_ly_trang_thai" and v == "mo_ho":   # SRS-5.1zzzzzzz426 (2.1): câu mơ hồ không nằm trong ô pháp lý
                for k in KHOA_PHAP_LY:
                    conv.prop.fields.pop(k, None)
    ds = plan.get("tien_ich_gan")
    if isinstance(ds, list) and _vai_co_bang_chung(plan.get("tien_ich_gan_trich_dan"), loi_khach):
        conv.prop.fields["_tien_ich_gan"] = ",".join(m for m in TIEN_ICH_GAN if m in ds)


# (cụm khẳng định trên bản tin, điều kiện được phép). Chỉ đọc chữ của BẢN TIN bot viết.
# SRS-5.1zzzzzzz524: mã kích hoạt môi giới do DB cấp lúc admin duyệt đăng ký (`dang_ky_moi_gioi_cap_ma`) — chuỗi máy sinh, không phải ý khách.
_MA_KICH_HOAT = re.compile(r"(?i)(?<![0-9A-Z])AOND-[0-9A-F]{10}(?![0-9A-Z])")
# SRS-5.1zzzzzzz527: mã khách môi giới đưa cho khách mình giới thiệu (`khach_gioi_thieu.ma_khach`), khách nhắn cho trợ lý để nối hồ sơ.
_MA_KHACH = re.compile(r"(?i)(?<![0-9A-Z])KH-?[0-9A-F]{8}(?![0-9A-Z])")


def _them_khach_gt(kq: dict | None) -> str:
    """Câu thêm vào tin báo admin khi khách này do một môi giới gửi (SRS-5.1zzzzzzz527)."""
    if not (kq or {}).get("ok"):
        return ""
    return f" Khách do môi giới {kq.get('ma_moi_gioi') or '?'} ({kq.get('ten_moi_gioi') or 'chưa có tên'}) gửi, mã {kq.get('ma_khach')}."
# SRS-5.1zzzzzzz526 (chủ dự án 18/11: "làm giống sếp" — bản anh Luận: FDA chỉ nhận rao bán, ai tới mua / tìm thuê thì dẫn đúng chỗ): phía mua
# TẮT theo mặc định; khách cần mua / thuê được chuyển cho người phụ trách (`bao_can_nguoi`). PHIA_MUA=bat trả lại vòng tư vấn mua như trước.
PHIA_MUA_BAT = os.environ.get("PHIA_MUA", "tat") == "bat"
_KD_CHINH_CHU = re.compile(r"(?i)chính chủ")
_KD_PHAP_LY = re.compile(r"(?i)(sổ hồng|sổ đỏ|sổ riêng|hoàn công|pháp lý (?:rõ ràng|đầy đủ|chuẩn|sạch|minh bạch))")
_KD_HEM_XE_HOI = re.compile(r"(?i)(?<![\wÀ-ỹ])(hẻm xe hơi|hẻm ô tô|hxh)(?![\wÀ-ỹ])")
_KD_HEM = re.compile(r"(?i)(?<![\wÀ-ỹ])(hẻm|ngõ|kiệt)(?![\wÀ-ỹ])")
# "mặt tiền 5m" / "mặt tiền ngang" là BỀ NGANG (định dạng), không phải khẳng định nhà mặt tiền đường.
_KD_MAT_TIEN = re.compile(r"(?i)(?<![\wÀ-ỹ])(mặt tiền|mt)(?![\wÀ-ỹ])(?!\s*(?:ngang\b|rộng\b|\d))")
_KD_TIEN_ICH = {"cho": r"gần chợ|chợ búa", "truong_hoc": r"trường học|gần trường", "benh_vien": r"bệnh viện", "sieu_thi": r"siêu thị",
                "cong_vien": r"công viên", "ttm": r"trung tâm thương mại|\bttm\b"}
_KD_MOI_XAY = re.compile(r"(?i)(mới xây|xây mới)")
_KD_NHA_MOI = re.compile(r"(?i)(nhà mới)")   # SRS-5.1zzzzzzz484: khách nói "nhà mới" (mã `moi`) thì bản tin ghi được nhà mới, không ghi mới xây
# Tả khu / sự kiện / tình trạng không có loại dữ kiện nào để khách xác nhận (SRS-208 / 213) — bản tin không được viết.
_KD_KHONG_CO_NGUON = re.compile(r"(?i)(giữ gìn|sạch sẽ|sầm uất|nhiều người hỏi|nhiều người quan tâm|khách hỏi nhiều|nhiều khách hỏi|đông dân cư)")


def _khang_dinh_khong_co_du_lieu(reply: str, conv: "Conversation") -> list[str]:
    """Cụm bản tin 📋 KHẲNG ĐỊNH vai / pháp lý / đường vào / tiện ích / tình trạng mà dữ kiện căn không xác nhận. Không có 📋 → []."""
    if "📋" not in (reply or ""):
        return []
    tin = _than_ban_tin(reply)
    phan = f"{tin[0]}\n{tin[1]}" if tin else reply
    f = conv.prop.fields
    tien_ich = set(str(f.get("_tien_ich_gan") or "").split(","))
    duong = f.get("_duong_vao")
    ra: list[str] = []

    def them(rx, duoc: bool):
        if not duoc:
            ra.extend(m.group(0) for m in (rx.finditer(phan) if hasattr(rx, "finditer") else re.finditer(rx, phan, re.I)))

    them(_KD_CHINH_CHU, getattr(conv, "vai_phi", None) == SellerRole.CHU_NHA)   # vai một nguồn với phí (Đợt 4, AU-03): người rao ≥ N tin bán tính như MG
    them(_KD_PHAP_LY, bool((loai := loai_phap_ly(f)) and loai.la_so))
    them(_KD_HEM_XE_HOI, duong == "hem_xe_hoi")
    them(_KD_HEM, duong in ("hem", "hem_xe_hoi"))
    them(_KD_MAT_TIEN, duong == "mat_tien")
    for ma, rx in _KD_TIEN_ICH.items():
        them(re.compile(rf"(?i)({rx})"), ma in tien_ich)
    them(_KD_MOI_XAY, f.get("_tinh_trang_nha") == "moi_xay")
    them(_KD_NHA_MOI, f.get("_tinh_trang_nha") in ("moi_xay", "moi"))
    them(_KD_KHONG_CO_NGUON, False)
    gap: dict[str, str] = {}
    for x in ra:
        gap.setdefault(x.lower(), x)
    return sorted(gap)


# Bản tin in nguyên tên khối của khuôn ("Gạch đầu dòng:", "Mô tả:" — bắn thử 26/10 tin rao đất). Chỉ soát đầu dòng của bản tin 📋.
_NHAN_KHOI_RE = re.compile(r"(?im)^\s*(?:\d\)\s*)?(tiêu đề|mô tả|gạch đầu dòng|câu mời chốt|cta)\s*:")


def _nhan_khoi_trong_tin(reply: str) -> list[str]:
    if "📋" not in (reply or ""):
        return []
    return sorted({m.group(1).lower() for m in _NHAN_KHOI_RE.finditer(reply.split("📋", 1)[1])})


def _dong_tieu_de(reply: str) -> str:
    """Dòng tiêu đề của bản tin 📋 — một chỗ cho mọi bước kiểm (SRS-5.1zzzzzzz109). Bản nháp đầu: dòng mở "📋 Em sẽ rao như vầy…:" rồi
    tiêu đề ở dòng chữ kế; bản cập nhật ghi tiêu đề NGAY trên dòng 📋 ("📋 Bản tin cập nhật: <tiêu đề>"). Bản trước luôn lấy dòng kế,
    nên với bản cập nhật các bước kiểm soi nhầm đoạn mô tả. Không có 📋 → ""."""
    if "📋" not in (reply or ""):
        return ""
    dong = reply.split("📋", 1)[1].splitlines()
    tren = dong[0].split(":", 1)[1].strip() if dong and ":" in dong[0] else ""
    return tren or next((d for d in dong[1:] if d.strip()), "")


_SO_DON_VI_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(m²|m2|mét vuông|triệu\s*/\s*m[²2]|tỷ|tỉ|triệu|phòng ngủ|pn\b|tầng|lầu|mét\b|m\b)", re.I)
_SO_RE = re.compile(r"\d+(?:[.,]\d+)?")


def _so_la_so_voi_nguon(reply: str, nguon: str) -> list[str]:
    """Con số kèm đơn vị trong `reply` mà KHÔNG có (sai số 5 %) trong chuỗi nguồn — lõi chung của lưới số phía mua
    (`_so_khong_co_trong_can`) và phía bán (`_so_khong_co_trong_tin`, SRS-5.1zzzzzzz218)."""
    def so(v: str) -> float | None:
        try:
            return float(v.replace(".", "").replace(",", ".")) if v.count(",") == 1 and v.count(".") >= 1 else float(v.replace(",", "."))
        except ValueError:
            return None

    cho_phep: set[float] = set()
    for m in _SO_RE.findall(nguon):
        x = so(m)
        if x is None:
            continue
        cho_phep.add(x)
        if x >= 1e6:   # giá ghi bằng số nguyên đồng ("12500000000") → cho phép cả 12,5 (tỷ) / 12500 (triệu)
            cho_phep |= {x / 1e9, x / 1e6}
    la: list[str] = []
    for m in _SO_DON_VI_RE.finditer(reply):
        v = so(m.group(1))
        if v is None or any(abs(v - x) <= 0.05 * max(1.0, x) for x in cho_phep):
            continue
        la.append(m.group(0).strip())
    return la


def _so_khong_co_trong_tin(reply: str, conv: "Conversation") -> list[str]:
    """Phía BÁN (SRS-5.1zzzzzzz218, chat anh Luận 26/10: bản tin in "diện tích đất 41,6m²" — model nhân 5,2 × 8 trong khi chủ nhà nói đất
    34,5m²; khách phải hỏi "Ai nói 41.6m2?"): con số kèm đơn vị trong BẢN TIN rao mà không có ở ô tin của mọi căn trong rổ lẫn lời khách từ
    đầu cuộc chat. Số TÍNH ra (ngang × dài) không phải dữ liệu khách nói — đúng lớp lỗi cần bắt, nên không cộng thêm."""
    nguon = " ".join(str(v) for li in conv.listings for v in li.prop.fields.values() if isinstance(v, str))
    nguon += " " + " ".join(t.content for t in conv.history if t.role == "user" and t.content)
    return _so_la_so_voi_nguon(reply, nguon)


def _so_khong_co_trong_can(reply: str, can: list[dict] | None, conv: "Conversation", system: str = "") -> list[str]:
    """Con số kèm đơn vị (m², tỷ, triệu, triệu/m², phòng ngủ, tầng) trong lời bot phía mua mà KHÔNG có ở dòng căn đưa cho model, khối số
    tính sẵn (thuế phí / tài chính tham khảo) hay lời khách (SRS-5.1zzzzzzz179 mục 5 — lớp lỗi MOSO AI mắc 25/10: tóm tắt "36–57 m²" trong khi
    thẻ hiện 21–29 m²). So số với sai số 5 % để chấp nhận làm tròn (207,9 → 208); mã tin / link / giờ không có đơn vị nên không bị soi."""
    from .mua import dong_can
    if not can and du_an_mua.TIEU_DE not in system:
        return []
    nguon = " ".join(dong_can(c) for c in can)
    for c in can:
        gia = c.get("price_vnd")
        if isinstance(gia, (int, float)) and gia > 0:
            nguon += f" {gia / 1e9:g} {gia / 1e6:g}"
    for t in conv.history[-8:]:
        if t.role == "user" and t.content:
            nguon += " " + t.content
    for dau, rong in (("SỐ TÍNH THEO CĂN", 1200), ("SỐ LIỆU TÀI CHÍNH THAM KHẢO", 1500), ("=== VAY TRẢ GÓP", 1200), (du_an_mua.TIEU_DE, du_an_mua.CAT_KIEN_THUC + 2500),
                      (phap_ly.TIEU_DE_DIEU_LUAT, phap_ly.CAT_DIEU * 3 + 1500)):
        k = system.find(dau)
        if k >= 0:
            nguon += " " + system[k:k + rong]
    return _so_la_so_voi_nguon(reply, nguon)


# Giá trị DẠNG KÍCH THƯỚC chỉ thuộc ô kích thước / diện tích (SRS-5.1zzzzzzz132; bắn thử 22/10: khách gõ "5x10", AI nhét cả vào
# `dien_tich_trang_thiet_bi` và cổng bằng chứng nhận vì cụm có thật). "4m" / "5m" KHÔNG tính (hẻm 4m, ngang 5m là hợp lệ ở ô riêng).
_O_KICH_THUOC = frozenset({"kich_thuoc", "dien_tich", "dien_tich_dat", "dien_tich_nha", "dien_tich_mong_muon", "tho_cu", "mat_tien",
                           "lo_gioi_hem", "lo_gioi_duong", "chieu_cao_tran"})
_DANG_KICH_THUOC = re.compile(r"^\s*\d+(?:[.,]\d+)?\s*(?:x|×|\*)\s*\d+(?:[.,]\d+)?\s*(?:m2|m²|m)?\s*$|^\s*\d+(?:[.,]\d+)?\s*(?:m2|m²|mét vuông|m vuông|met vuong)\s*$", re.I)


def _la_kich_thuoc(v: object) -> bool:
    return isinstance(v, str) and _DANG_KICH_THUOC.match(v) is not None


def _tieu_de_sai_don_vi(reply: str) -> bool:
    """Tiêu đề bản tin ghi kích thước kèm m² ("5x20m²") — sai đơn vị: 5x20 là kích thước lô, diện tích là 100m² (bắn thử KB2 20/10,
    SRS-5.1zzzzzzz91). Chỉ so bố cục chữ của dòng tiêu đề."""
    tieu_de = _dong_tieu_de(reply)
    return re.search(r"\d\s*[x×*]\s*\d+(?:[.,]\d+)?\s*m\s*[²2]", tieu_de) is not None


def _ty_thap_phan(x: str | None) -> str:
    """Cách nói giá lẻ → số thập phân để so số: "9 tỷ 2" → "9.2 tỷ", "9 tỷ rưỡi" → "9.5 tỷ", "9 tỷ 250" → "9.25 tỷ" (SRS-5.1zzzzzzz567)."""
    x = re.sub(r"(?i)(?<![\d.,])(\d+)\s*(?:tỷ|tỉ)\s*rưỡi", r"\1.5 tỷ", str(x or ""))
    return re.sub(r"(?i)(?<![\d.,])(\d+)\s*(?:tỷ|tỉ)\s*(\d{1,3})(?![\d.,]|\s*(?:m|pn|phòng|lầu|tầng|trệt|wc|x)|\s*[²×])",
                  lambda m: f"{m[1]}.{m[2].rstrip('0') or '0'} tỷ", x)


def _them_gia_tieu_de(reply: str, prop: "Property") -> str | None:
    """Tiêu đề chỉ thiếu GIÁ và không có con số tiền nào khác → code nối giá vào cuối tiêu đề, khỏi gọi lại model (SRS-5.1zzzzzzz567).
    Tiêu đề có giá khác, dài quá, hay ô giá là cả câu → None (viết lại như cũ)."""
    gia, tieu_de = str(prop.fields.get("gia") or "").strip(), _dong_tieu_de(reply)
    if not tieu_de.strip() or "zalo" not in reply.lower() or not re.fullmatch(r"(?i)\d+(?:[.,]\d+)?\s*(?:tỷ|tỉ|triệu)(?:\s*/\s*(?:tháng|m²|m2))?", gia) or re.search(
            r"(?i)\d\s*(?:tỷ|tỉ|triệu|tr\b)", tieu_de):
        return None
    truoc, sau = reply.split("📋", 1)
    moi = truoc + "📋" + sau.replace(tieu_de, f"{tieu_de.rstrip(' .·')} · {gia}", 1)
    return None if _tieu_de_thieu(moi, prop) else moi


def _bo_cau_binh_gia(reply: str, cum: list[str]) -> str | None:
    """Bỏ đúng CÂU có nhận xét mức giá khỏi đoạn mô tả bản tin, khỏi gọi lại model (SRS-5.1zzzzzzz567). Chỉ bỏ chữ của chính bot. Cụm nằm ở tiêu
    đề, gạch đầu dòng, câu mời chốt, hay bỏ xong mô tả còn dưới hai câu → None (viết lại như cũ)."""
    tieu_de = _dong_tieu_de(reply)
    truoc, sau = reply.split("📋", 1) if "📋" in reply else ("", "")
    doan = re.split(r"(\n\s*\n)", sau)
    con = {_gon(c) for c in cum}
    for i, d in enumerate(doan):
        if not d.strip() or d.lstrip().startswith("-") or tieu_de.strip() in d or "zalo" in d.lower() or "?" in d.strip()[-1:]:
            continue
        cau = re.split(r"(?<=[.!?…])\s+", d.strip())
        giu = [c for c in cau if not any(x in _gon(c) for x in con)]
        if len(giu) == len(cau):
            continue
        if len(giu) < 2:
            return None
        doan[i] = " ".join(giu)
    moi = "".join(doan)
    return truoc + "📋" + moi if moi != sau and not any(x in _gon(moi) for x in con) else None


def _tieu_de_thieu(reply: str, prop: "Property") -> list[str]:
    """Ý bắt buộc mà dòng tiêu đề bản tin (dòng có chữ đầu tiên sau dòng 📋) không có — hiện kiểm GIÁ: con số của ô giá phải có trong
    tiêu đề (SRS-5.1zzzzzzz86). Không có 📋 hay căn chưa có giá → []. Không đọc ý: chỉ so số."""
    if "📋" not in (reply or "") or not prop.fields.get("gia"):
        return []
    tieu_de = _dong_tieu_de(reply)
    gia = prop.fields["gia"]
    so_gia = _so_trong(_ty_thap_phan(gia))
    thieu = [f"giá ({gia})"] if so_gia and not (so_gia & _so_trong(_ty_thap_phan(tieu_de))) else []
    # SRS-5.1zzzzzzz218 (bắn thử 27/10: tiêu đề Nguyễn Trãi 28 từ dù AD_FORMAT "15–25 từ" — chưa lưới nào đếm): đếm chữ, bỏ icon.
    # SRS-5.1zzzzzzz302: số thập phân ("34,5m²", "12,5 tỷ") là MỘT từ như `wc -w` của ban-thu — trước đây tách dấu phẩy thành hai, tiêu đề
    # 24 từ đếm ra 26–27 nên gọi lại model ở hầu hết bản tin (thử quota CLI 30/10: Sonnet 3/3 bản tin bị gọi lại).
    so_tu = len([w for w in re.sub(r"[^\w\s]", " ", re.sub(r"(?<=\d)[.,](?=\d)", "", tieu_de)).split() if w])
    if so_tu > TIEU_DE_TOI_DA_TU:
        thieu.append(f"độ dài: {so_tu} từ, quá {TIEU_DE_TOI_DA_TU} — rút gọn")
    return thieu


# Ngưỡng GỌI LẠI model vì tiêu đề dài: prompt vẫn dặn 15–25 từ (AD_FORMAT), lưới chỉ bắt khi quá 30 (chủ dự án 30/10, SRS-5.1zzzzzzz303 —
# tiêu đề 26–30 từ không đáng một lần gọi lại).
TIEU_DE_TOI_DA_TU = 30


def _tieu_de_can_ho_co_mt(reply: str, prop: "Property") -> bool:
    """Tiêu đề căn hộ / chung cư có chữ "MT" đứng riêng (bắn thử 211 KB3: "Bán căn hộ Masteri MT Q.2…") — người mua đọc "MT" là mặt
    tiền, căn hộ không có mặt tiền (SRS-5.1zzzzzzz109). Chỉ so chữ của dòng tiêu đề."""
    return prop.group is PropertyGroup.CONDO and re.search(r"(?<![\wÀ-ỹ])MT(?![\wÀ-ỹ])", _dong_tieu_de(reply)) is not None


def _than_ban_tin(reply: str) -> tuple[str, str] | None:
    """(tiêu đề, thân) của một bản tin 📋: bỏ dòng đầu ("📋 Em sẽ rao như vầy…"), đoạn đầu là tiêu đề, đoạn cuối có dấu hỏi là câu hỏi
    khách (không phải tin rao). Chỉ cắt theo bố cục AD_FORMAT, không đọc ý. Không đủ tiêu đề + thân → None."""
    if "📋" not in (reply or ""):
        return None
    sau = reply.split("📋", 1)[1].split("\n", 1)
    doan = [d.strip() for d in re.split(r"\n\s*\n", sau[1] if len(sau) > 1 else "") if d.strip()]
    if doan and "?" in doan[-1]:
        doan = doan[:-1]
    return (doan[0], "\n\n".join(doan[1:])) if len(doan) >= 2 else None


_DONG_CAP_NHAT_RE = re.compile(r"(?i)📋?[ \t]*bản tin (?:đã )?(?:cập nhật|sửa)(?: lại)?[ \t]*:")


def _gan_dau_ban_tin(reply: str) -> str:
    """Bản tin cập nhật mà model viết dòng mở THIẾU dấu 📋 (ban-thu-ban 27/10 sau SRS-219: "Đúng rồi anh, … nha anh. Bản tin cập nhật:" nối
    cuối câu dẫn, 3/4 lượt) → tách câu dẫn và gắn lại đúng dòng "📋 Bản tin cập nhật:". Không có dấu thì cả hệ thống coi lượt đó là chat
    thường: lưới bản tin không chạy, bản khách duyệt lấy nhầm bản cũ (`_ban_tin_da_trinh`). Cùng lớp với dòng mở bản nháp đầu thiếu 📋
    (`prompts.cat_truoc_mo_dau`, SRS-5.1zzzzzzz80). Chỉ chạm lời có bố cục tin rao (gạch đầu dòng) — SRS-5.1zzzzzzz222."""
    if not reply or "📋" in reply or not _is_formatted_post(reply):
        return reply
    m = _DONG_CAP_NHAT_RE.search(reply)
    if not m:
        return reply
    truoc, sau = reply[:m.start()].rstrip(), reply[m.end():]
    sau = sau if sau.startswith(("\n", "\r")) else " " + sau.lstrip()
    return ((truoc + "\n\n") if truoc else "") + "📋 Bản tin cập nhật:" + sau


def _phan_chat_quanh_ban_tin(reply: str) -> str:
    """Phần CHAT của một lượt có bản tin 📋: câu dẫn trước dấu 📋 + câu chốt sau bản tin (cắt theo bố cục, một nguồn `delivery.tach_ban_tin`,
    SRS-5.1zzzzzzz219 / 373). Lượt không có 📋 → cả lời."""
    truoc, _ban, chot = tach_ban_tin(reply)
    return (truoc + "\n" + chot).strip()


def _ban_tin_truoc(conv: "Conversation") -> str:
    """Thân bản tin 📋 gần nhất bot đã gửi (chữ sau dấu 📋) — rỗng nếu chưa có."""
    for t in reversed(conv.history):
        if t.role == "assistant" and t.content and "📋" in t.content:
            return t.content.split("📋", 1)[1]
    return ""


def _do_giong_ban_tin(a: str, b: str) -> float:
    """Độ giống hai bản tin (0–1) trên chữ bỏ dấu, bỏ khoảng trắng thừa — chỉ so hình thức."""
    gon = lambda x: re.sub(r"\s+", " ", bo_dau(x or "").lower()).strip()
    if not gon(a) or not gon(b):
        return 0.0
    return difflib.SequenceMatcher(None, gon(a), gon(b)).ratio()


BAN_TIN_GIONG_TOI_DA = 0.92   # bản tin cập nhật giống bản trước hơn mức này sau khi khách dặn sửa = chưa sửa


def _la_ban_nhap(reply: str) -> bool:
    """Lời bot là BẢN TIN rao (có dấu 📋, dòng mở bản nháp, hoặc bố cục tin có gạch đầu dòng) — không phải lời chat thường (SRS-5.1zzzzzzz204)."""
    return bool(reply) and ("📋" in reply or _MO_DAU_RE.search(reply) is not None or _is_formatted_post(reply))


def _ban_tin_da_trinh(conv: "Conversation", can: "Listing | None" = None) -> tuple[str, str] | None:
    """Bản tin 📋 cuối cùng bot gửi cho căn `can` (mặc định căn đang nói; từ lượt căn đó bắt đầu) — chính bản khách vừa duyệt."""
    for t in reversed(conv.history[(can or conv.active).history_start:]):
        if t.role == "assistant" and "📋" in t.content:
            return _than_ban_tin(t.content)
    return None


_BOT_GUI_ANH_RE = re.compile(r"(?i)(?<![\wà-ỹđ])em\s+(?:sẽ\s+)?(?:gửi|chụp)\s+(?:thêm\s+)?(?:(?:vài|mấy|một|ít)\s+)?(?:tấm\s+)?(?:ảnh|hình)")


def _bot_hua_gui_anh(loi: str) -> bool:
    """Lời bot PHÍA BÁN nói "em gửi (thêm) ảnh" — ngược vai: ảnh căn là chủ nhà chụp gửi, bot không có ảnh nào để gửi chủ nhà
    (SRS-5.1zzzzzzz228 mục 4, ban-thu-srd 27/10: "Anh có muốn em gửi thêm ảnh thực tế để tin nổi bật hơn không ạ?"). Chỉ soi phần CHAT: thân bản tin
    📋 viết cho NGƯỜI MUA, câu mời chốt "nhắn Zalo cho em, em gửi thêm hình" đúng vai và AD_FORMAT cho phép (SRS-5.1zzzzzzz306)."""
    return bool(loi) and _BOT_GUI_ANH_RE.search(_phan_chat_quanh_ban_tin(loi)) is not None


def _ba_chu_dau(reply: str) -> tuple[str, ...]:
    return tuple(re.findall(r"\w+", (reply or "").lower())[:3])


def _cung_mo_dau(reply: str, truoc: str) -> bool:
    """Hai lượt bot liền nhau cùng mở bằng ba chữ đầu ("Em xin lỗi anh…" ×6 với anh K., "Cô yên tâm…" ×5 với cô S. — khách ảo 26/10,
    SRS-5.1zzzzzzz213). Lưới này có từ SRS-118, bị gỡ cùng luật giọng ở SRS-207; khách ảo cho thấy gỡ nó làm bot lặp mở đầu."""
    a = _ba_chu_dau(reply)
    return len(a) == 3 and a == _ba_chu_dau(truoc)


def khoi_mo_dau_vua_dung(conv: "Conversation") -> str:
    """Dữ kiện cho lượt viết lời (SRS-5.1zzzzzzz301): các tiếng / cụm mở đầu em đã dùng ở ba lời gần nhất (chữ trước dấu phẩy đầu, tối đa 4 chữ)
    và nhắc đây không phải lượt đầu. Thử bằng quota CLI 30/10: Haiku mở bằng "Ồ" bốn lượt, lượt 3 tự "Em chào anh ạ" giữa chừng — chế độ soát
    gọn (SRS-298) chỉ ghi log lỗi lặp nên đưa dữ kiện vào prompt trước, không gọi lại model."""
    loi = [t.content for t in conv.history if t.role == "assistant" and t.content and "📋" not in t.content.split("\n", 1)[0]][-3:]
    if not loi:
        return ""
    mo = []
    for l in loi:
        dau = re.split(r"[,.!?\n]", l.strip(), maxsplit=1)[0].strip()
        if dau and len(dau.split()) <= 4 and dau not in mo:
            mo.append(dau)
    return ("\n\nĐANG GIỮA CUỘC CHAT (không chào lại, không giới thiệu tên)."
            + (f" Mở đầu em vừa dùng gần đây: {' · '.join(chr(34) + m + chr(34) for m in mo)} — lượt này mở KHÁC (tiếng khác hoặc vào thẳng ý)." if mo else "")
            + "\n")


def _cau_lap_luot_truoc(reply: str, truoc: str) -> str | None:
    """Một CÂU (≥ 6 chữ) của lời vừa viết trùng gần nguyên văn một câu lời bot lượt trước ("Em cứ thong thả bàn với bạn nha" ×2, "Hiện bên
    em chưa có căn nào ở Gò Vấp hay Phú Nhuận…" ×3 — khách ảo 26/10). So chữ bỏ dấu, bỏ dấu câu; không đụng bản tin 📋 và link."""
    if not reply or not truoc:
        return None
    gon = lambda c: re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", bo_dau(c).lower())).strip()
    cu = {gon(c) for c in re.split(r"[.!?\n]+", truoc) if len(c.split()) >= 6}
    for c in re.split(r"[.!?\n]+", reply):
        if len(c.split()) >= 6 and "http" not in c and "📋" not in c and gon(c) in cu:
            return c.strip()
    return None




_PHI_PHAN_TRAM_RE = re.compile(r"(?<![\d.,])(1|0[.,]5)\s?%")


def _phi_lech_vai(loi: str, role: SellerRole, thue: bool) -> str | None:
    """Con số phí (%) trong lời bot phía bán phải khớp `muc_phi` theo vai (SRS-5.1zzzzzzz227, ban-thu-srd 27/10: vai CHƯA rõ mà bot viết
    "Phí bên em với chủ nhà là 1% giá chốt" — model gộp câu mẫu "1% nếu là chủ nhà, 0.5% nếu là môi giới" thành một mức đoán vai).
    Trả mức đúng để dặn model, None khi khớp / không nói phí bằng %. Tin thuê: nêu % mà không nêu mức theo tháng là sai (SRS-5.1zzzzzzz559)."""
    # SRS-5.1zzzzzzz567: câu nói thuế / lệ phí trước bạ ("lệ phí trước bạ 0,5%") không phải phí dịch vụ — trước đây bắt oan mọi câu đáp thuế.
    loi = re.sub(r"(?i)trước bạ[^\d.!?\n]{0,30}\d+(?:[.,]\d+)?\s?%", "", loi or "")
    loi = "\n".join(c for c in re.split(r"(?<=[.!?…])\s+|\n", loi or "")
                    if not re.search(r"(?i)thuế|trước bạ|công chứng", c) or re.search(r"(?i)bên em|môi giới|gửi bán|dịch vụ", c))
    if "phí" not in loi.lower():
        return None
    noi = {m.group(1).replace(",", ".") for m in _PHI_PHAN_TRAM_RE.finditer(loi)}
    if not noi:
        return None
    dung = muc_phi(role, thue)
    if dung is None:
        return "chủ đầu tư: phí theo thoả thuận riêng, KHÔNG báo con số %"
    if thue:
        return None if "tháng" in loi.lower() else dung
    return None if noi == {m.group(1).replace(",", ".") for m in _PHI_PHAN_TRAM_RE.finditer(dung)} else dung


# ── Bảng luật soát hình thức (SRS-5.1zzzzzzz318, audit AU-06) ──────────────────────────────────────────────────────────────────────────────
# MỘT bảng cho lần soát lời (`Engine._soat_hinh_thuc`). Mỗi dòng: (tên, nhóm, hàm). Nhóm "ly_do" = gọi lại model (tối đa một lần); "mem" = luật
# giọng / lặp, chỉ ghi log (chế độ gọn là đường duy nhất từ Đợt 8, SRS-5.1zzzzzzz319; cột "soát lại bản gọi lại" bỏ cùng lần soát thứ hai). Trước đây lần gọi lại có danh sách chép
# riêng: lưới SRS-292 (không rao lại 📋 cho tin đang hiển thị) chỉ nằm ở danh sách đó, mà chế độ gọn không chạy lần soát thứ hai → lưới không chạy ở
# production. Hàm nhận (engine | None, conv, lời, ngữ cảnh) và trả danh sách lý do; luật cần engine / ngữ cảnh không đánh dấu soát lại.

def _soat_tieu_de(eng, conv, reply, nc) -> list[str]:
    thieu_td = _tieu_de_thieu(reply, conv.prop)
    return ["Bản tin vừa viết có TIÊU ĐỀ thiếu " + ", ".join(thieu_td) + "; tiêu đề 15–25 từ khi dữ liệu đủ, đủ vị trí · diện tích · giá."] if thieu_td else []


def _soat_lo_rieng(eng, conv, reply, nc) -> list[str]:
    lo_rieng = _lo_thong_tin_rieng(reply, conv.prop)
    return (["Bản tin rao vừa viết có thông tin RIÊNG của chủ (" + ", ".join(lo_rieng) + ") — bản tin lên web cho người mua "
             "đọc, bỏ hẳn các ý đó khỏi bản tin."] if lo_rieng else [])


def _soat_khang_dinh(eng, conv, reply, nc) -> list[str]:
    kd = _khang_dinh_khong_co_du_lieu(reply, conv)
    return (["Bản tin rao vừa viết khẳng định " + ", ".join(f"\"{x}\"" for x in kd) + " nhưng chủ nhà CHƯA xác nhận điều đó (vai, giấy tờ, "
             "đường vào, tiện ích quanh nhà, tình trạng nhà chưa rõ hoặc khách nói ngược lại) — bỏ hẳn các ý đó khỏi tiêu đề, mô tả và gạch "
             "đầu dòng, KHÔNG đoán."] if kd else [])


def _soat_ten_khoi(eng, conv, reply, nc) -> list[str]:
    nhan = _nhan_khoi_trong_tin(reply)
    return (["Bản tin rao vừa viết in tên khối (" + ", ".join(f"\"{x}:\"" for x in nhan) + ") — tên khối trong BỐ CỤC chỉ để em biết "
             "thứ tự, KHÔNG in ra; viết thẳng nội dung."] if nhan else [])


# SRS-5.1zzzzzzz343 (ca 3 của SRS-342): từ vựng NỘI BỘ trong LỜI BOT (không đọc lời khách) — "rổ" / "rổ hàng" là chữ hệ thống, khách không hiểu.
_TU_NOI_BO_RE = re.compile(r"(?<![\wÀ-ỹ])rổ(?: hàng)?(?![\wÀ-ỹ])", re.I)


def _soat_hinh_thuc_tu_vung_noi_bo(reply: str) -> list[str]:
    """Lời bot có chữ nội bộ ("rổ", "rổ hàng") → lý do gọi lại model một lần."""
    return (["Lời vừa viết dùng chữ nội bộ \"rổ\" — nói với khách là \"các căn anh/chị đã gửi\" / \"tin của anh/chị\", KHÔNG dùng chữ \"rổ\"."]
            if _TU_NOI_BO_RE.search(reply or "") else [])


def _soat_tu_noi_bo(eng, conv, reply, nc) -> list[str]:
    return _soat_hinh_thuc_tu_vung_noi_bo(reply)


def _soat_da(eng, conv, reply, nc) -> list[str]:
    return ["Lời vừa viết mở đầu bằng \"Dạ\" — câu đầu phải vào thẳng nội dung, không \"Dạ\"."] if _mo_dau_da(reply) else []


def _soat_phi_vai(eng, conv, reply, nc) -> list[str]:
    phi_dung = _phi_lech_vai(reply, conv.vai_phi, conv.prop.is_rental) if conv.role != "buyer" else None
    return ([f"Lời vừa viết báo phí % không đúng vai người rao đã biết — mức đúng: \"{phi_dung}\". Vai CHƯA rõ thì nêu đủ cả hai "
             "mức như vậy hoặc hỏi khéo khách là chủ nhà hay môi giới, KHÔNG tự đoán một vai."] if phi_dung else [])


def _soat_tin_dang_hien(eng, conv, reply, nc) -> list[str]:   # SRS-5.1zzzzzzz292
    if not (conv.y_luot.get("_tin_dang_hien_ngoai_chat") and "📋" in reply):
        return []
    return ["Tin của khách ĐANG HIỂN THỊ trên web (tạo ngoài cuộc chat) — KHÔNG rao lại bản tin 📋, KHÔNG hỏi duyệt / đăng; nói ngắn "
            "điều khách vừa bổ sung đã cập nhật vào tin."]


def _soat_mot_cau_hoi(eng, conv, reply, nc) -> list[str]:   # SRS-5.1zzzzzzz252 (chủ dự án 28/10: "dặn hỏi 1 câu rồi mà nó lại hỏi nhiều thế")
    return (["Lời vừa viết hỏi khách NHIỀU HƠN MỘT câu — mỗi lượt chỉ hỏi MỘT ý (một dấu \"?\"), hỏi xong thì dừng chờ khách trả lời; "
             "ý còn lại để lượt sau."] if _nhieu_cau_hoi(reply) else [])


# SRS-5.1zzzzzzz367 — bất biến: lời bot chỉ hỏi ô hệ thống chọn cho lượt (hoặc điều khách vừa hỏi lại); không bao giờ hỏi ô hệ thống tự tra
# (`schema.O_HE_THONG_TRA`) hay ô đã có giá trị. AI khai ô mà lời hỏi + cụm nguyên văn; code kiểm cụm, so tập được phép, lệch thì gọi lại.
_KHOI_O: dict[str, frozenset[str]] = {   # khối hỏi còn lại sau `viec_luot` → ô nó được hỏi (xác nhận Q4 hỏi cả ô đã có giá trị)
    "mat_tien": frozenset({"mat_tien"}), "hoi_du_an": frozenset({"du_an"}), "hoi_trung_ten": frozenset({"du_an"}),
    "tach_ban_thue": frozenset({"gia", "gia_thue"}),
}
_O_DIEN_TICH = frozenset({"dien_tich", "dien_tich_dat", "dien_tich_nha"})   # hỏi "đất hay nhà" (Q4 d) chạm cả ba
# Ô cùng nhóm (schema.FACETS) là cùng một ý hỏi với khách — "sổ đỏ riêng" khi hệ thống chọn `phap_ly_hoan_cong`, "ngang x dài" khi chọn
# `dien_tich_dat`. Chấm 02/11 (SRS-5.1zzzzzzz368): so đúng khoá thì 34 lượt bị gọi lại oan, có lượt bản viết lại bỏ luôn câu hỏi ô được chọn.
_NHOM_O: dict[str, frozenset[str]] = {k: frozenset(keys) for _, _, keys in FACETS for k in keys}


def _o_duoc_hoi(conv: "Conversation") -> set[str]:
    """Ô hệ thống chọn cho lượt: cụm ô vừa chọn hỏi, ô của việc `viec_luot`, ô của khối hỏi còn lại."""
    v = conv.y_luot.get("_viec") or {}
    cho = set(conv.cum_vua_hoi or []) | ({v["o"]} if v.get("o") else set())
    for k in conv.y_luot.get("_khoi") or []:
        cho |= _KHOI_O.get(k, frozenset())
    if cho & _O_DIEN_TICH:
        cho |= _O_DIEN_TICH
    if conv.y_luot.get("_gia_chua_quy"):   # SRS-5.1zzzzzzz520: giá chủ cho chưa quy ra tiền — câu hỏi số tiền là đúng việc của lượt
        cho |= {"gia"}
    return cho


def _khai_o_hoi(eng, conv: "Conversation", reply: str) -> list[dict] | None:
    """AI (model bóc tách) khai các ô lời bot hỏi; chỉ giữ mục có cụm NGUYÊN VĂN trong lời. Nhớ theo lời trong lượt (lời đầu, bản viết lại).
    None = AI không chạy được — lượt vẫn đi, không chặn."""
    nho = conv.y_luot.setdefault("_khai_hoi", {})
    if reply in nho:
        return nho[reply]
    tu = conv.y_luot.get("_hoi_tu_khai")
    if tu and _cung_loi(tu[0], reply):   # SRS-5.1zzzzzzz511: lời bước viết tự khai ô hỏi — khỏi lượt gọi model soát riêng
        nho[reply] = [x for x in tu[1] if _trich_dan_khop(x.get("trich"), reply)]
        return nho[reply]
    tin = f"TIN NGƯỜI BÁN VỪA NHẮN:\n{conv.loi_khach_luot[:1500]}\n\nLỜI TRỢ LÝ SẮP GỬI:\n{reply[:3000]}"
    try:
        with _do(conv, "soat_o_hoi"):
            data = eng._provider.extract(SOAT_O_HOI_SYSTEM, [Message("user", tin)], soat_o_hoi_schema())
    except Exception as e:   # noqa: BLE001 — soát là lưới, model hỏng thì lượt vẫn đi
        log.warning("Soát ô hỏi lỗi: %s", type(e).__name__)
        nho[reply] = None
        return None
    ds = data.get("cau_hoi") if isinstance(data, dict) else None
    if not isinstance(ds, list):
        nho[reply] = None
        return None
    kq = [x for x in ds if isinstance(x, dict) and isinstance(x.get("o"), str) and _trich_dan_khop(x.get("trich"), reply)]
    nho[reply] = kq
    return kq


def _cung_loi(a: str, b: str) -> bool:
    """Hai bản lời là một (chỉ khác dấu, markdown, chữ "Dạ" code bỏ, dấu bản tin code gắn) — bản viết lại thì khác."""
    ka, kb = (re.sub(r"[\W_]+", "", (x or "").lower()) for x in (a, b))
    return bool(ka and kb) and (ka in kb or kb in ka)


def _hoi_sai_o(eng, conv: "Conversation", reply: str) -> list[tuple[str, str, str]]:
    """(ô, cụm trích, lý do) cho mỗi chỗ lời bot hỏi ngoài bất biến SRS-5.1zzzzzzz367. Phía mua không xét (hỏi nhu cầu, không có ô tin)."""
    if conv.role == "buyer" or not (reply or "").strip():
        return []
    khai = _khai_o_hoi(eng, conv, reply) or []
    cho, f, v = _o_duoc_hoi(conv), conv.prop.fields, conv.y_luot.get("_viec") or {}
    cung_nhom = set(cho).union(*(_NHOM_O.get(o, frozenset()) for o in cho))
    out: list[tuple[str, str, str]] = []
    for x in khai:
        o, trich = x["o"], str(x.get("trich") or "")
        if x.get("khach_vua_hoi") is True and _trich_dan_khop(x.get("trich_khach"), conv.loi_khach_luot):
            continue
        if o in O_HE_THONG_TRA:
            out.append((o, trich, f'hỏi khách {nhan_o_ngan(o)} ("{trich}") — ô này hệ thống tự xác định, không hỏi khách'))
        elif o not in FIELD_LABELS or o in cho:
            continue
        elif f.get(o):
            out.append((o, trich, f'hỏi lại {nhan_o_ngan(o)} ("{trich}") — khách đã cho thông tin này'))
        elif v.get("ten") == "hoi_o" and o not in cung_nhom:
            chon = ", ".join(nhan_o_ngan(c) for c in sorted(cho)) or "không ô nào"
            out.append((o, trich, f'hỏi {nhan_o_ngan(o)} ("{trich}") — lượt này hệ thống chọn hỏi {chon}'))
    return out


def _soat_hoi_dung_o(eng, conv, reply, nc) -> list[str]:
    sai = _hoi_sai_o(eng, conv, reply)
    return ([f"Lời vừa viết {'; '.join(l for _, _, l in sai)}. Bỏ phần hỏi đó, giữ phần còn lại của lời (câu hỏi đúng ô hệ thống chọn giữ "
             "nguyên)."] if sai else [])


def _bo_cau_hoi_sai(reply: str, trich: list[str]) -> str:
    """Bản cuối vẫn hỏi ngoài bất biến sau lần gọi lại duy nhất → gọt đúng VẾ hỏi sai (code chỉ bỏ chữ của chính bot, không viết chữ mới):
    trong câu chứa cụm, bỏ vế (tách theo dấu phẩy) có cụm — "đường nào, phường nào, tỉnh nào vậy?" → "đường nào, tỉnh nào vậy?"; câu chỉ
    có một vế thì bỏ cả câu. Gọt hết chữ thì giữ nguyên lời (không gửi rỗng) — log để soi."""
    trich = [t for t in trich if t]
    ra: list[str] = []
    for cau in re.split(r"(?<=[.!?…])\s+", reply):
        if not any(_trich_dan_khop(t, cau) for t in trich):
            ra.append(cau)
            continue
        ve = [v for v in re.split(r",\s*", cau) if not any(_trich_dan_khop(t, v) for t in trich)]
        moi = ", ".join(v.strip() for v in ve if v.strip()).rstrip(" ,")
        if moi:
            if cau.rstrip().endswith("?") and not moi.endswith("?"):
                moi = moi.rstrip(".!…") + "?"
            ra.append(moi[:1].upper() + moi[1:])
    kq = " ".join(ra).strip()
    if not kq:
        log.warning("Gọt câu hỏi sai thì hết chữ — giữ lời (ô sai vẫn còn)")
        return reply
    return kq


def _co_the_viet_lai_tin(conv: "Conversation", captured: list[str]) -> bool:
    """SRS-5.1zzzzzzz368: lượt sau bản nháp có thể phải rao lại bản tin (cần khuôn `AD_FORMAT`) — khách không duyệt, dặn cách viết, hay vừa
    đổi / thêm ô tin (theo AI bóc tách). Lượt duyệt suông / hỏi phí / tán gẫu không kèm khuôn."""
    if conv.duyet_luot == "dong_y":
        return False
    return conv.duyet_luot == "khong_dong_y" or bool(conv.y_luot.get("yeu_cau_viet") or conv.y_luot.get("xin_xem_tin")) or any(not o.startswith("_") for o in captured or [])


def _soat_hua_gui_anh(eng, conv, reply, nc) -> list[str]:
    return (["Lời vừa viết nói \"em gửi ảnh\" cho chủ nhà — ngược vai: ảnh căn là CHỦ NHÀ chụp gửi cho em; muốn xin ảnh thì mời "
             "chủ nhà chụp gửi."] if conv.role != "buyer" and _bot_hua_gui_anh(reply) else [])


def _soat_lap(eng, conv, reply, nc) -> list[str]:
    """SRS-5.1zzzzzzz213 / 277 / 219: lặp mở đầu / lặp nguyên câu của BA lời bot gần nhất (bỏ lời có 📋); lời có bản tin thì soi phần chat quanh
    bản tin so với lượt trước. Kiểm HÌNH THỨC lời của chính bot, không đọc ý."""
    out: list[str] = []
    truoc = next((t.content for t in reversed(conv.history) if t.role == "assistant" and t.content), "")
    gan = [t.content for t in reversed(conv.history) if t.role == "assistant" and t.content and "📋" not in t.content][:3]
    if "📋" not in reply:
        if any(_cung_mo_dau(reply, t) for t in gan):
            out.append("Mấy lượt gần đây em đã mở đầu bằng cùng mấy chữ này — lượt này đổi cách mở (vào thẳng ý, hoặc đáp điều khách vừa "
                       "nói), không lặp lời khen / xin lỗi / trấn an đã nói.")
        lap = _cau_lap_luot_truoc(reply, "\n".join(gan))
        if lap:
            out.append(f"Câu \"{lap[:60]}\" lặp gần nguyên văn lời em ở lượt trước — khách đã đọc rồi: bỏ câu đó, hoặc nói ngắn hơn bằng "
                       "chữ khác; mỗi ý (chưa có căn, cứ nhắn lại, em sẽ báo) chỉ nói MỘT lần trong cuộc chat.")
    else:
        chat_nay, chat_truoc = _phan_chat_quanh_ban_tin(reply), _phan_chat_quanh_ban_tin(truoc)
        if chat_nay and chat_truoc:
            if _cung_mo_dau(chat_nay, chat_truoc):
                out.append("Câu dẫn trước bản tin mở bằng cùng mấy chữ với lượt trước — lượt này đổi câu dẫn, hoặc bỏ hẳn và vào thẳng dòng 📋 "
                           "(theo khối GIỌNG).")
            lap = _cau_lap_luot_truoc(chat_nay, chat_truoc)
            if lap:
                out.append(f"Câu \"{lap[:60]}\" quanh bản tin lặp gần nguyên văn lượt trước — câu dẫn và câu hỏi chốt mỗi lượt một cách "
                           "nói khác (hỏi đã ưng chưa / còn chỗ nào chỉnh / đăng luôn nhé), ngắn thôi.")
    return out


def _soat_phuong_cu(eng, conv, reply, nc) -> list[str]:
    moi = eng._phuong_moi_cua_cu(conv)
    if moi and ("📋" in reply or _is_formatted_post(reply)) and ten_tran(moi) not in bo_dau(reply):
        return [f"Bản tin vừa viết ghi phường theo tên CŨ — từ 01/07/2025 phường đó nay là {moi}: ghi \"{moi}\" trong tiêu đề / mô tả "
                f"(được kèm tên cũ trong ngoặc), người mua tìm theo tên phường mới."]
    return []


def _soat_mt_can_ho(eng, conv, reply, nc) -> list[str]:
    return (["Tiêu đề căn hộ có chữ \"MT\" — người mua đọc là mặt tiền; căn hộ không có mặt tiền, viết đủ tên dự án, không "
             "viết tắt \"MT\"."] if _tieu_de_can_ho_co_mt(reply, conv.prop) else [])


def _soat_don_vi(eng, conv, reply, nc) -> list[str]:
    return (["Tiêu đề ghi kích thước kèm m² (vd \"5x20m²\") — sai: viết diện tích bằng m² (vd \"100m²\") hoặc kích thước "
             "không kèm m² (vd \"5x20m\")."] if _tieu_de_sai_don_vi(reply) else [])


_la_ban_tin = _la_ban_nhap   # cùng một phép nhận bản tin (📋 / dòng mở / bố cục) — SRS-5.1zzzzzzz505 gộp hai hàm trùng thân


_SU_THAT_CHO = "_su_that_cho_ap"   # khoá nội bộ trong kế hoạch: lời khách gần đây, chờ ghi mã sự thật sau khi áp thao tác (SRS-5.1zzzzzzz544)


def _ke_hoach_doi_can(plan: dict | None) -> bool:
    """Kế hoạch AI có thao tác có thể đổi căn đang nói: mở căn mới (`add`) hay nhắm căn cụ thể (target / targets / trích căn) — SRS-5.1zzzzzzz544.
    Đọc cấu trúc đầu ra AI, không đọc chữ khách."""
    return any(isinstance(op, dict) and (op.get("op") == "add" or op.get("target") or op.get("targets") or op.get("trich_dan_can"))
               for op in ((plan or {}).get("operations") or []))


def _khoa_su_that_truoc_can_khac(plan: dict, loi_cuoi: str) -> set[str]:
    """Mã sự thật khách nói TRƯỚC cụm "căn khác" của thao tác `add` trong cùng tin ("sổ hồng riêng nha, à anh còn căn nữa…") — thuộc căn đang nói
    trước thao tác (SRS-5.1zzzzzzz545). Chỉ so vị trí các cụm AI trích trong tin khách, không đọc ý bằng từ khoá."""
    gon = lambda x: re.sub(r"\s+", " ", bo_dau(str(x or "")).lower()).strip()
    tin = gon(loi_cuoi)
    can_khac = next((gon(op.get("can_khac_trich")) for op in (plan.get("operations") or [])
                     if isinstance(op, dict) and op.get("op") == "add" and op.get("can_khac_trich")), "")
    moc = tin.find(can_khac) if can_khac else -1
    if moc < 0:
        return set()
    ra = set()
    for khoa in [k for k, _, _ in SU_THAT_CAN] + ["tien_ich_gan"]:
        trich = gon(plan.get(f"{khoa}_trich_dan"))
        if trich and 0 <= tin.find(trich) < moc:
            ra.add(khoa)
    return ra


def _ke_hoach_theo_khoa(plan: dict, khoa: set[str], giu: bool) -> dict:
    """Bản sao kế hoạch chỉ giữ (giu=True) hoặc bỏ (giu=False) các mã sự thật `khoa` cùng cụm trích của chúng."""
    ten = {x for k in khoa for x in (k, f"{k}_trich_dan")}
    return {k: v for k, v in plan.items() if (k in ten) == giu}


def ghi_su_that_cho(conv: "Conversation", plan: dict) -> None:
    """Ghi mã sự thật đã hoãn (nếu có) — gọi sau khi áp thao tác, hoặc ở nhánh không áp thao tác (SRS-5.1zzzzzzz544). Mặc định vào căn đang nói
    sau thao tác; mã khách nói trước cụm "căn khác" thì vào căn đang nói trước thao tác (SRS-5.1zzzzzzz545)."""
    cho = plan.pop(_SU_THAT_CHO, None)
    if cho is None:
        return
    gan_khach, id_truoc = cho
    truoc = next((li for li in conv.listings if li.listing_id == id_truoc), None)
    cu = (_khoa_su_that_truoc_can_khac(plan, gan_khach[-1] if gan_khach else "")
          if truoc is not None and truoc is not conv.active else set())
    if cu:
        id_sau = conv.active_listing_id
        conv.active_listing_id = truoc.listing_id
        try:
            _ghi_su_that_can(conv, _ke_hoach_theo_khoa(plan, cu, giu=True), gan_khach)
        finally:
            conv.active_listing_id = id_sau
    _ghi_su_that_can(conv, _ke_hoach_theo_khoa(plan, cu, giu=False), gan_khach)


def _ke_hoach_ghi_o(plan: dict | None) -> bool:
    """Kế hoạch AI có thao tác ghi dữ liệu căn (update / add kèm fields) — SRS-5.1zzzzzzz354."""
    return any(isinstance(op, dict) and op.get("op") in ("update", "add") and op.get("fields")
               for op in ((plan or {}).get("operations") or []))


def _gon(x: str) -> str:
    return re.sub(r"\s+", " ", x or "").strip().lower()


def _binh_gia_trong_tin(eng, conv, reply: str) -> list[str] | None:
    """SRS-5.1zzzzzzz336: cụm NHẬN XÉT MỨC GIÁ trong BẢN TIN — AI (model bóc tách) đọc nghĩa, code chỉ nhận cụm có NGUYÊN VĂN trong tin
    (gộp khoảng trắng, vì tin xuống dòng giữa cụm). None = AI không chạy được."""
    tin = reply.split("📋", 1)[1] if "📋" in reply else reply
    try:
        with _do(conv, "soat_binh_gia"):
            # SRS-5.1zzzzzzz567: kèm điều chủ đã nói — "còn bớt lộc" chủ tự nói mà tin ghi lại từng bị bắt oan.
            bot_gia = conv.prop.fields.get("thuong_luong") or "chưa nói gì"
            data = eng._provider.extract(SOAT_BINH_GIA_SYSTEM, [Message("user", f"CHỦ NHÀ NÓI VỀ BỚT GIÁ: {bot_gia}\n\nBẢN TIN:\n{tin[:4000]}")],
                                         soat_binh_gia_schema())
    except Exception as e:   # noqa: BLE001 — soát là lưới phụ, model hỏng thì lượt vẫn đi
        log.warning("Soát bình luận giá lỗi: %s", type(e).__name__)
        return None
    cum = data.get("cum") if isinstance(data, dict) else None
    if not isinstance(cum, list):
        return None
    goc = _gon(tin)
    return [c.strip() for c in cum if isinstance(c, str) and c.strip() and _gon(c) in goc]


def _soat_binh_luan_gia(eng, conv, reply, nc) -> list[str]:
    """Chỉ soát BẢN TIN (điều phối 02/11, SRS-5.1zzzzzzz336: tin rao công khai không khen / chê giá). Lời CHAT không còn lưới ép viết lại
    (SRS-5.1zzzzzzz431, chủ dự án 12/11 "xóa lưới chặn và bắt bot viết lại đi") — bot phía bán nói nhẹ theo khối NHẬN XÉT GIÁ hệ thống tính
    (SRS-5.1zzzzzzz429); không có khối đó thì prompt dặn không tự đoán."""
    if not _la_ban_tin(reply):
        return []
    cum = _binh_gia_trong_tin(eng, conv, reply) or []
    nc["cum_gia"] = cum
    return (["Bản tin vừa viết nhận xét mức giá (" + ", ".join(f"\"{c}\"" for c in cum) + ") — bỏ hẳn các câu đó khỏi bản tin: chỉ nêu "
             "đúng con số giá chủ đưa (và chủ cho thương lượng nếu chủ đã nói), không khen / chê giá, không hứa người mua được bớt."]
            if cum else [])


def _soat_so_can_mua(eng, conv, reply, nc) -> list[str]:
    can_mua, system = nc.get("can_mua"), nc.get("system") or ""
    so_la = _so_khong_co_trong_can(reply, can_mua, conv, system + "\n" + conv.y_luot.get("_ket_qua_tra", "")) if (can_mua or du_an_mua.TIEU_DE in system) else []
    return (["Lời vừa viết có con số không có trong dữ liệu căn (" + ", ".join(f"\"{x}\"" for x in so_la) + ") — diện tích, giá, "
             "giá mỗi m², số phòng, số tầng CHỈ được lấy đúng số ở dòng của căn (hoặc số khách đã nói), không ước lượng, không "
             "làm tròn khác, không cộng gộp."] if so_la else [])


def _soat_dap_ok_dai(eng, conv, reply, nc) -> list[str]:   # SRS-5.1zzzzzzz232
    if (conv.role == "buyer" and conv.y_luot.get("lich_cho") and conv.y_luot.get("tha_tim") == "dong_y" and not conv.y_luot.get("mua")
            and _dap_ok_qua_dai(reply)):
        return ["Khách chỉ đáp ngắn đồng ý và lịch hẹn ĐÃ ghi — đáp đúng MỘT câu rất ngắn (tối đa khoảng 12 từ"
                "), KHÔNG nhắc lại lịch / căn / người phụ trách, KHÔNG hỏi thêm."]
    return []


def _soat_so_trong_tin(eng, conv, reply, nc) -> list[str]:   # SRS-5.1zzzzzzz218: "41,6m²" là 5,2 × 8 model tự nhân
    so_tin = _so_khong_co_trong_tin(reply, conv) if (_la_ban_tin(reply) and conv.role != "buyer") else []
    return (["Bản tin vừa viết có con số chủ nhà KHÔNG hề nói (" + ", ".join(f"\"{x}\"" for x in so_tin) + ") — mọi số trong tin "
             "chỉ lấy đúng số ở DỮ LIỆU BĐS / lời chủ nhà; KHÔNG tự nhân ngang × dài ra diện tích, không ước lượng, không làm tròn khác."]
            if so_tin else [])


def _soat_yeu_cau_viet(eng, conv, reply, nc) -> list[str]:   # SRS-5.1zzzzzzz218: khách dặn cách viết → lượt này rao lại, khác bản trước
    yc = conv.y_luot.get("yeu_cau_viet") if conv.listing_proposed and conv.role != "buyer" else None
    if not yc:
        return []
    dan = " / ".join(f"\"{x}\"" for x in yc)
    if "📋" not in reply:
        return [f"Khách vừa dặn cách viết bản tin ({dan}) mà lượt này KHÔNG gửi bản tin cập nhật — phải RAO LẠI ngay bản tin "
                "(mở \"📋 Bản tin cập nhật:\") thể hiện đúng ý dặn, không chỉ hứa sẽ sửa, không hỏi lại điều khách vừa nói rõ."]
    if _do_giong_ban_tin(reply.split("📋", 1)[1], _ban_tin_truoc(conv)) >= BAN_TIN_GIONG_TOI_DA:
        return [f"Khách vừa dặn cách viết bản tin ({dan}) mà bản tin cập nhật gần như Y NGUYÊN bản trước — sửa ĐÚNG chỗ khách "
                "dặn cho thấy rõ khác biệt (tiêu đề / mô tả / gạch đầu dòng), chỗ khách không nhắc giữ nguyên."]
    return []


LUAT_SOAT: tuple[tuple[str, str, Callable[..., list[str]]], ...] = (
    ("tieu_de", "ly_do", _soat_tieu_de),
    ("lo_rieng", "ly_do", _soat_lo_rieng),
    ("khang_dinh", "ly_do", _soat_khang_dinh),   # SRS-5.1zzzzzzz320: một lưới thay bia_hem / bia_chi_tiet / bia_phap_ly
    ("ten_khoi", "ly_do", _soat_ten_khoi),
    ("tu_noi_bo", "ly_do", _soat_tu_noi_bo),   # SRS-5.1zzzzzzz343
    ("da_mo_dau", "ly_do", _soat_da),
    ("phi_vai", "ly_do", _soat_phi_vai),
    ("tin_dang_hien", "ly_do", _soat_tin_dang_hien),
    ("mot_cau_hoi", "ly_do", _soat_mot_cau_hoi),
    ("hoi_dung_o", "ly_do", _soat_hoi_dung_o),   # SRS-5.1zzzzzzz367: một bất biến, một chỗ chặn
    ("hua_gui_anh", "ly_do", _soat_hua_gui_anh),
    ("lap", "mem", _soat_lap),
    ("phuong_cu", "ly_do", _soat_phuong_cu),
    ("mt_can_ho", "ly_do", _soat_mt_can_ho),
    ("don_vi", "ly_do", _soat_don_vi),
    ("binh_luan_gia", "ly_do", _soat_binh_luan_gia),
    ("so_can_mua", "ly_do", _soat_so_can_mua),
    ("dap_ok_dai", "mem", _soat_dap_ok_dai),
    ("so_trong_tin", "ly_do", _soat_so_trong_tin),
    ("yeu_cau_viet", "ly_do", _soat_yeu_cau_viet),
)
# SRS-5.1zzzzzzz352: luật giữ SỰ THẬT / TIỀN / RIÊNG TƯ — khi phải chọn giữa bản đầu và bản viết lại (cả hai còn lệch), lệch nhóm này nặng hơn lệch
# hình thức (hai câu hỏi, tên khối…). Ca `cao_lo`: bản đầu chỉ lệch một luật hình thức (bắt oan), bản viết lại thêm "4 tầng" bịa.
LUAT_SU_THAT = frozenset({"lo_rieng", "khang_dinh", "phi_vai", "tin_dang_hien", "binh_luan_gia", "so_can_mua", "so_trong_tin"})


def _chay_luat_soat(eng, conv, reply: str, nc: dict, bo_mem: bool = False) -> list[tuple[str, str, str]]:
    """(tên luật, nhóm, lý do) theo đúng thứ tự `LUAT_SOAT`. SRS-5.1zzzzzzz483 (chủ dự án 13/11: "tăng tốc lượt bản tin"): các luật độc lập,
    chỉ đọc lời — chạy SONG SONG; luật hỏi model (soát ô hỏi, soát bình luận giá) trước đây nối đuôi nhau ~3,5 s ở lượt bản tin. Mỗi luật một bản
    sao context (model của lượt, nguồn lượt) chép ở luồng gọi."""
    luat = [l for l in LUAT_SOAT if not (bo_mem and l[1] == "mem")]
    with ThreadPoolExecutor(max_workers=8) as ex:
        viec = [ex.submit(contextvars.copy_context().run, kiem, eng, conv, reply, nc) for _, _, kiem in luat]
        return [(ten, nhom, x) for (ten, nhom, _), v in zip(luat, viec) for x in v.result()]


def _nang_nhe(lech: list[tuple[str, str]]) -> tuple[int, int]:
    """(số lệch sự thật, số lệch hình thức) — so sánh bộ đôi: ít lệch sự thật hơn thắng, rồi mới tới hình thức."""
    nang = sum(1 for ten, _ in lech if ten in LUAT_SU_THAT)
    return nang, len(lech) - nang


class Engine:
    def __init__(
        self,
        provider: LLMProvider,
        fetcher: Callable[[str], FetchedMedia] = fetch_media,
        resolver: Callable[[str], list[tuple[str, str | None]]] | None = None,
        folder_namer: Callable[[str], str | None] | None = None,
        project_store: ProjectStore | None = None,
        conversation_store: ConversationStore | None = None,
        media_store: MediaStore | None = None,
        max_photos_per_listing: int = MAX_PHOTOS_PER_LISTING,
        nga_tu_resolver: Callable[[str | None], dict[str, str] | None] | None = None,
        dia_danh: TraDiaDanh | None = None,
    ):
        self._provider = provider
        self._fetcher = fetcher  # injectable so tests/offline don't hit the network
        self._da_xin_sao: set[str] = set()   # khách đã được xin chấm sao trong tiến trình này (kho ghi nền, SRS-5.1zzzzzzz104)
        self._max_photos = max_photos_per_listing  # cap photos KEPT per listing (storage cost)
        # url -> [(download_url, name|None)]; expands Google Drive folders/files when a
        # GOOGLE_API_KEY is configured. Default is a pass-through (one url, no name).
        self._resolve = resolver or (lambda url: [(url, None)])
        # "A | B" (ô AI gan_nga_tu) → {"phuong", "quan"} qua bảng giao_lo (giao_lo.dia_ban_tu_nga_tu). Mặc định tắt (test offline).
        self._nga_tu = nga_tu_resolver
        # Tra phường / quận / đường theo chữ rồi theo nghĩa (dia_danh.TraDiaDanh, SRS-5.1zzzzzzz60). Mặc định tắt (test offline).
        self._dia_danh = dia_danh
        # url -> the ENCLOSING folder's own name (a hint for grouping a multi-file batch).
        self._folder_name = folder_namer or (lambda url: None)
        # Kho tệp (Supabase Storage ở bản chạy thật, thư mục trên máy khi thử) — None = không giữ tệp
        # (only their vision read-out is), the behavior before this store existed.
        self._media_store = media_store
        self._projects = project_store or InMemoryProjectStore()
        # Optional durable store for listings; the in-memory dict is always the cache.
        self._convstore = conversation_store
        self._conversations: dict[str, Conversation] = {}
        # Transient: when a NEW project is created from a name that looks like a near-miss
        # (mishearing) of an existing one, register_project stashes the clarifying question here;
        # the ingest reply drains it into conv.pending_name_note so AOND ASKS ("nghi ngờ thì hỏi")
        # instead of silently forking a duplicate project/folder.
        self._pending_name_concern: tuple[str, str] | None = None
        # 20/10/2026 (SRS-5.1zzzzzzz84): một khách — một lượt một lúc. Bridge gom tin 2,5 s rồi gửi, KHÔNG xếp hàng theo khách: chủ
        # nhà nhắn tiếp lúc bot còn soạn (lượt 10–18 s) là hai lượt chạy song song trên cùng lịch sử — lượt sau gọi model khi lượt
        # trước vừa ghi lời bot → lịch sử kết thúc bằng tin bot → API 400 "assistant prefill". Lượt chat, luồng thử lại, tin nhắc
        # đều giữ khoá này khi đọc / ghi lịch sử. RLock: đường ảnh có thể gọi lại handle trong cùng luồng.
        self._khoa_luot: dict[str, threading.RLock] = {}
        self._khoa_tao = threading.Lock()

    def khoa_luot(self, user_key: str) -> threading.RLock:
        with self._khoa_tao:
            return self._khoa_luot.setdefault(user_key, threading.RLock())

    def _chuan_dia_danh(self, prop: Property, captured: list[str]) -> list[str]:
        """Ô quan / phuong / duong vừa bắt → tên chuẩn trong kho; trả các ô đổi. Đường: SRS-5.1zzzzzzz366 (chủ dự án 02/11, nguyên văn: "không
        hỏi lại tên đường nữa, tự áp tên vào") — kho ra MỘT tên trong khu khách nói (`TraDiaDanh.duong`: lệch dấu, sai 1–2 chữ, theo nghĩa;
        nhiều tên ngang nhau thì chọn theo quận đã biết; đường quận khác bị loại, SRS-362) → ghi luôn tên kho, không hỏi xác nhận; không ra
        tên nào → giữ chữ khách. Bản trước chỉ áp khi khác dấu, sai chữ thì hỏi khách (SRS-61 / 271). Khách mới nói quận cũng tra lại."""
        f, moi = prop.fields, {}
        if "quan" in captured and f.get("quan"):
            q = self._dia_danh.quan(f["quan"])
            if q and q != f["quan"]:
                moi["quan"] = q
        quan = moi.get("quan") or f.get("quan")
        if "phuong" in captured and f.get("phuong"):
            p = self._dia_danh.phuong(f["phuong"], quan)
            if p is None and hasattr(self._dia_danh, "xa"):   # không phải phường TP.HCM → xã / phường Tây Ninh (hợp nhất Long An, SRS-5.1zzzzzzz128)
                x = self._dia_danh.xa(f["phuong"])
                p = x["ten_day_du"] if x else None
                if x and x.get("ngoai_vung") and not f.get("quan"):   # Bình Phước cũ (nay thuộc Đồng Nai): ngoài vùng nhận tin, SRS-5.1zzzzzzz129
                    f["_ngoai_vung"] = x["tinh_cu"]
            if p and p != f["phuong"]:
                moi["phuong"] = p
        if "duong" in O_HE_THONG_TRA and ("duong" in captured or "quan" in moi or "quan" in captured) and f.get("duong"):
            d = self._dia_danh.duong(f["duong"], quan)
            if d and d["ten"] != f["duong"]:
                moi["duong"] = d["ten"]
                log.warning("Tên đường: áp tên kho (%s)", "khác dấu" if d["chac"] else "khớp gần")
                # Cùng tên trong dia_chi ("12 le van sy" → "12 Lê Văn Sỹ", "12 tran ninh trong" → "12 Trần Bình Trọng"): thay tại chỗ.
                if f.get("dia_chi"):
                    moi_dc = re.sub(re.escape(f["duong"]), d["ten"], f["dia_chi"], count=1, flags=re.IGNORECASE)
                    if moi_dc != f["dia_chi"]:
                        f["dia_chi"] = moi_dc
        return prop.update(moi) if moi else []

    # --- projects (condos/developments) ---------------------------------

    def _ma_phieu(self, user_key: str) -> str:
        """Mã phiếu của người vừa nói về dự án (SRS-5.1zzzzzzz249, chủ dự án 28/10/2026: "ai nhắn zalo thì dựa theo hạng đồng bạc vàng để
        vote cho kiến thức dự án, còn admin nhắn thì ghi thẳng"). Admin (bảng `admins`) → phiếu chắc chắn, vào kho chung ngay; người khác →
        hạng theo điểm uy tín (cùng công thức `gamification` của khối ĐIỂM TIN), chưa có căn nào thì Đồng. Engine tự tính — không nhận mã
        phiếu do model đưa (ô `nguon` của công cụ ghi nhớ chỉ là chữ ghi nguồn)."""
        if not user_key or user_key == "?" or la_ma_phieu(user_key):
            return user_key
        la_admin = getattr(self._convstore, "la_nhan_vien", None)
        if la_admin is not None and la_admin(user_key):
            return ma_phieu(user_key, admin=True)
        conv = self._conversations.get(user_key)
        can = [li for li in conv.listings if li.prop.fields] if conv is not None else []
        if not can:
            return ma_phieu(user_key, "dong")
        t = self._timeliness(conv, time.time())
        diem = g.user_score([g.property_score(do_du_tin(li, self._anh_du()), t) for li in can], num_listings=len(can))
        hang = self._hang(user_key, diem)   # SRS-5.1zzzzzzz473: hạng theo DB, một nguồn với nhãn "cần kiểm chứng thêm"
        return ma_phieu(user_key, {"Vàng": "vang", "Bạc": "bac"}.get(hang, "dong"))

    def _hang(self, user_key: str, diem_du_phong: float, moi: bool = False) -> str:
        """Hạng người rao (Đồng / Bạc / Vàng) — đọc DB (`hang_nguoi_ban`, SRS-5.1zzzzzzz473): cùng nguồn với trigger gắn nhãn
        "thông tin cần kiểm chứng thêm" (SRS-5.1zzzzzzz466). Trước đây bot nói hạng theo số `gamification` trong cuộc chat (độ kịp thời
        1,0 lúc mới chat → người mới rao một căn đã "Vàng") trong khi DB tính Đồng. Kho không có DB / lỗi → số `gamification`."""
        doc = getattr(self._convstore, "hang_nguoi_ban", None)
        if doc is not None:
            try:
                h = doc(user_key, moi=moi)
                if h:
                    return h
            except Exception as e:  # noqa: BLE001
                log.warning("hang lỗi: %s", e)
        return g.tier_for(diem_du_phong).value

    def register_project(
        self,
        name: str,
        amenities: list[str] | None = None,
        attributes: dict[str, str] | None = None,
        voter: str = "?",
    ) -> Project:
        """Register/ENRICH a project's shared facts. The project registry is GLOBAL — shared across ALL sellers. Mỗi điều người bán nói
        là một PHIẾU theo hạng (`_ma_phieu`); chỉ khi đủ phiếu (hoặc admin nói) mới vào kho chung — tiện ích cũng vậy (SRS-249)."""
        name = self._canonical_du_an(name)  # a variant/model name enriches the real project
        project = self._projects.get(name)
        if project is None:  # about to CREATE a new project — is it a near-miss of an existing one?
            concern = self.project_name_concern(name)
            if concern is not None and concern[0] == "near":
                self._pending_name_concern = (concern[1], concern[2])  # surfaced by the ingest reply → AOND asks
            project = Project(name=name)
        voter = self._ma_phieu(voter)
        for a in amenities or []:
            a = (a or "").strip()
            if a and a not in project.amenities:
                chot: dict[str, str] = {}
                merge_facts(chot, project.votes, {f"tiện ích: {a}": "có"}, voter)
                if chot:
                    project.amenities.append(a)
        merge_facts(project.attributes, project.votes, attributes or {}, voter)
        self._projects.save(project)
        return project

    def register_project_from_text(
        self, text: str, project_name: str | None = None, voter: str = "?"
    ) -> Project | None:
        """Extract a project's shared facts from free text (e.g. a lister's description).
        Pass `project_name` to attach the facts to a KNOWN project even when the text itself
        doesn't re-name it — used to record a seller's answer to a verify question as a vote.
        `voter` = the seller's id, so each seller counts once."""
        data = self._provider.extract(
            PROJECT_EXTRACTION_SYSTEM, [Message("user", text)], project_extraction_schema()
        )
        name = project_name or (data.get("ten_du_an") or "").strip()
        if not name:
            return None
        attrs: dict[str, str] = {}
        for key, label in (("dia_chi", "vị trí"), ("cong", "cổng"), ("an_ninh", "an ninh")):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                attrs[label] = val.strip()
        amenities = [a for a in (data.get("tien_ich") or []) if isinstance(a, str)]
        return self.register_project(name, amenities=amenities, attributes=attrs, voter=voter)

    def project_for(self, prop: Property, conv: "Conversation | None" = None) -> Project | None:
        """The registered project a listing belongs to (by its captured `du_an`), if any. `conv` → cộng thời gian khâu "du_an"."""
        if conv is None:
            return self._projects.get(prop.fields.get("du_an"))
        with _do(conv, "du_an"):
            return self._projects.get(prop.fields.get("du_an"))

    def project_name_concern(self, name: str) -> tuple[str, str, str] | None:
        """The "nghi ngờ thì hỏi" guard. When a project name read from a doc/seller is AMBIGUOUS,
        return (kind, canonical_project_name, question) so the caller can ASK instead of silently
        spawning a duplicate/mis-modelled project. Returns None when `name` confidently matches an
        existing project (the improved matcher already collapsed the variant) or is clearly new.

          kind="model" → `name` looks like a MẪU NHÀ (unit_type) of an existing project; a model
                         name is never a project. canonical = that project's name.
          kind="near"  → `name` shares its distinctive tail with an existing project (maybe the
                         same place under a different lead — a developer name, a mishearing…).
                         canonical = the suspected existing project's name.
        Sub-names can clash across projects, so this only SUSPECTS — the seller confirms."""
        name = (name or "").strip()
        if not name or self._projects.get(name) is not None:
            return None  # empty, or a confident match → not ambiguous
        # (a) does it look like a MODEL of an existing project? (Cosmo, Fusion Gen 5…)
        for p in self._projects.all():
            if p.find_unit_type(name) is not None:
                return ("model", p.name, cau_mau.cau("du_an_hoi_mau_nha", ten=name, du_an=p.name))
        # (b) near-miss to an existing project — a likely mishearing/typo. Two shapes, both worth
        #     a confirm: the difference is at the FRONT (same distinctive tail tokens, e.g. "Nhã
        #     Đạt Phú Định" vs "…Phú Định") OR at the TAIL (long shared prefix, e.g. "Nyah Phú
        #     BÌNH" vs "Nyah Phú ĐỊNH"). Character-exact after cleaning — not blind fuzzy.
        q_tokens = normalize_project_name(name).split()
        qs = "".join(q_tokens)
        for p in self._projects.all():
            p_tokens = normalize_project_name(p.name).split()
            ps = "".join(p_tokens)
            if not qs or not ps or qs == ps or q_tokens == p_tokens:
                continue
            shared_tail = q_tokens[-2:] == p_tokens[-2:]
            prefix = 0
            for a, b in zip(qs, ps):
                if a != b:
                    break
                prefix += 1
            shared_prefix = prefix >= 0.6 * min(len(qs), len(ps))
            if shared_tail or shared_prefix:
                return ("near", p.name, cau_mau.cau("du_an_hoi_trung_ten", ten=name, du_an=p.name))
        return None

    def _canonical_du_an(self, name: str | None) -> str:
        """Map a raw project name (as heard/read) to the CANONICAL registered project name BEFORE
        it is used to build any SharePoint path — so every spelling/apostrophe/prefix variant, and
        a MẪU NHÀ name used as a project ("Cosmo"), all land in ONE folder + one project record
        instead of spawning duplicates. This is the SOURCE fix that stops the folder mess. Falls
        back to the raw name for a genuinely new project (nothing registered matches)."""
        if not name:
            return name or ""
        p = self._projects.get(name)          # collapses apostrophe/spacing/prefix variants
        if p is not None:
            return p.name
        concern = self.project_name_concern(name)
        if concern is not None and concern[0] == "model":  # a model name → its project's folder
            return concern[1]
        return name

    def _drain_name_concern(self, conv: "Conversation") -> str:
        """Return and clear the pending near-miss clarifying question (set by register_project when
        a new project name looked like a mishearing of an existing one). Empty when there's none.
        SRS-5.1zzzzzzz254 (chủ dự án 28/10: "cùng vị trí mới cần hỏi"): chỉ hỏi khi dự án trong kho CÙNG vị trí với căn đang nói."""
        nghi, self._pending_name_concern = self._pending_name_concern, None
        if not nghi or not self._cung_vi_tri_du_an(conv, nghi[0]):
            return ""
        return nghi[1]

    def _cung_vi_tri_du_an(self, conv: "Conversation", ten: str) -> bool:
        """Căn đang nói (phường / quận / đường khách đã nói) nằm trong "vị trí" của dự án `ten` trong kho. So chữ bỏ dấu, không đoán: một bên
        chưa có vị trí thì KHÔNG coi là cùng."""
        p = self._projects.get(ten)
        vi_tri = bo_dau(str((p.attributes.get("vị trí") if p is not None else "") or ""))
        f = conv.active.prop.fields if conv.listings else {}
        if not vi_tri:
            return False
        for k in ("phuong", "quan", "duong"):
            v = re.sub(r"^(phuong|quan|xa|thi tran|duong)\s+", "", bo_dau(str(f.get(k) or "")).strip())
            if not v:
                continue
            mau = rf"\b(quan|q\.?)\s*{re.escape(v)}\b" if v.isdigit() else rf"\b{re.escape(v)}\b"
            if re.search(mau, vi_tri):
                return True
        return False

    def _hoi_trung_ten(self, conv: "Conversation", reply: str) -> str:
        """Câu "🤔 có phải dự án X" là câu hỏi DUY NHẤT của lượt (SRS-5.1zzzzzzz252 / 254): lời đã có câu hỏi thì để sang lượt chat sau
        (`_khoi_hoi_trung_ten`, thay câu hỏi kế); không thì nối vào lời."""
        q = conv.pending_name_note or self._drain_name_concern(conv)
        conv.pending_name_note = ""
        if not q:
            return reply
        if "?" in reply.split("📋", 1)[0]:
            conv.pending_name_note = q
            return reply
        return reply + "\n\n🤔 " + _xung_ho_cau(q, *self._goi_toi(conv))

    def _khoi_hoi_trung_ten(self, conv: "Conversation") -> str:
        q, conv.pending_name_note = conv.pending_name_note, ""
        if not q:
            return ""
        return ("\n\n=== ƯU TIÊN LƯỢT NÀY — HỎI TÊN DỰ ÁN (hệ thống nghi trùng một dự án CÙNG vị trí trong kho): ===\n"
                f"Việc lượt này (thay {NHAN_VIEC_LUOT}): {q}\n")

    def register_unit_type(
        self, project_name: str, name: str, specs: dict[str, str], voter: str = "?"
    ) -> UnitType | None:
        """Attach a house model / unit type to its project (creating the project if new)."""
        if not project_name or not name:
            return None
        project_name = self._canonical_du_an(project_name)  # attach to the real project, not a variant
        project = self._projects.get(project_name) or Project(name=project_name)
        unit_type = project.find_unit_type(name)
        if unit_type is None:
            unit_type = UnitType(name=name)
            project.unit_types.append(unit_type)
        merge_facts(unit_type.specs, unit_type.votes, {k: v for k, v in specs.items() if v}, self._ma_phieu(voter))
        self._projects.save(project)
        return unit_type

    def register_unit_type_from_text(
        self, text: str, project_name: str | None = None, name: str | None = None, voter: str = "?"
    ) -> UnitType | None:
        """Extract a house model's specs from free text (a brochure read-out OR a seller's
        chat answer). Pass `project_name`/`name` to attach the specs to a KNOWN model even when
        the text doesn't re-name it — how the bot LEARNS a model from a chat answer, not just
        a file. (An empty model is harmless — acquisition still asks and learning still retries
        while it has no facts.)"""
        data = self._provider.extract(
            UNIT_TYPE_EXTRACTION_SYSTEM, [Message("user", text)], unit_type_extraction_schema()
        )
        name = name or (data.get("ten_mau_nha") or "").strip()
        project_name = project_name or (data.get("ten_du_an") or "").strip()
        if not name or not project_name:
            return None
        labels = {"dien_tich": "diện tích", "so_phong_ngu": "số phòng ngủ", "so_tang": "số tầng",
                  "mat_tien": "mặt tiền", "huong": "hướng", "layout": "bố trí"}
        specs = {label: data[key].strip() for key, label in labels.items()
                 if isinstance(data.get(key), str) and data[key].strip()}
        return self.register_unit_type(project_name, name, specs, voter=voter)

    def _ingest_doc_bytes(
        self, data: bytes, media_type: str, project_name: str, kind: str = "tài liệu",
        title: str | None = None, assistant_name: str = "Đ•ai", nguoi_gui: str = "",
    ) -> dict[str, str]:
        """A brochure / phân lô the seller sends (already fetched bytes) → transcribed once to a faithful .md and stored on the project,
        ready for cheap grounded Q&A. See [[aioi-data-model]]. `nguoi_gui` = Zalo ID người gửi (tài liệu chờ duyệt, SRS-249)."""
        markdown = self._provider.describe_media(
            [(data, media_type)], build_transcribe_instruction(assistant_name, kind),
            max_tokens=8192,  # full multi-page transcription needs headroom (don't truncate)
        ).strip()
        doc = self._save_project_doc(project_name, kind, title or kind, markdown, nguoi_gui=nguoi_gui)
        self._hoc_lo_tu_tai_lieu(project_name, markdown, nguoi_gui)
        return doc

    def _hoc_lo_tu_tai_lieu(self, project_name: str, markdown: str, nguoi_gui: str = "") -> int:
        """Bản vẽ phân lô / mặt bằng / bảng lô vừa chép → rổ lô của dự án (SRS-5.1zzzzzzz445, chủ dự án 12/11/2026: "t đưa bản vẽ xong nó sẽ
        lưu lại dữ liệu dự án, dự án có 50 lô"). AI đọc bản chép, kê mọi lô có mã + thuộc tính; mỗi thuộc tính là phiếu của người gửi (admin →
        chắc chắn; người khác → chưa chắc chắn, vẫn dùng kèm nhãn). Không có danh sách lô → không làm gì. Trả số lô đã ghi."""
        if not (markdown or "").strip():
            return 0
        try:
            r = self._provider.extract(DANH_SACH_LO_SYSTEM, [Message("user", markdown[:30000])], danh_sach_lo_schema())
        except Exception as e:  # noqa: BLE001 — tài liệu .md vẫn lưu; rổ lô là phần thêm
            log.warning("hoc_lo: đọc danh sách lô lỗi (%s)", type(e).__name__)
            return 0
        lo = [x for x in (r.get("lo") or []) if isinstance(x, dict) and str(x.get("ma_so_can") or "").strip()]
        project = self._projects.get(self._canonical_du_an(project_name)) if lo else None
        if project is None:
            return 0
        voter = self._ma_phieu(nguoi_gui) if nguoi_gui else "?"
        for x in lo:
            tt = x.get("thuoc_tinh") if isinstance(x.get("thuoc_tinh"), dict) else {}
            project.upsert_unit(str(x["ma_so_can"]).strip(), {str(k): str(v).strip() for k, v in tt.items() if str(v).strip()}, voter=voter)
        self._projects.save(project)
        return len(lo)

    def _save_project_doc(self, project_name: str, kind: str, title: str, markdown: str, nguoi_gui: str = "") -> dict[str, str]:
        """Store a grounded Markdown doc on a project: upload the .md to the kho tệp `<dự án>/_Chung` (bucket riêng, best-effort) and append it to `Project.docs` (persisted), so the bot can re-read it
        later for grounded answers. Re-saving the same title REPLACES the old copy."""
        project_name = self._canonical_du_an(project_name)  # one folder per project, not per spelling
        # SHARED knowledge must never carry personal identity — strip it (and neutralise a legal-cert
        # title that embeds the owner's name) before storing anywhere AOND can relay it.
        title = _redact_doc_title(title)
        markdown = _redact_personal_data(markdown)
        project = self._projects.get(project_name) or Project(name=project_name)
        ma = self._ma_phieu(nguoi_gui) if nguoi_gui else ""
        if not la_chac_chan(ma) and any(d.get("title") == title and la_chac_chan(d.get("nguoi_gui")) for d in project.docs):
            title += " (người bán gửi)"   # SRS-5.1zzzzzzz555 (audit chat Zalo P1-6): không thay tài liệu admin cùng tiêu đề — lưu bản riêng
        web_url = item_id = ""
        if self._media_store is not None:
            try:
                ref = self._media_store.upload(
                    f"{project_name}/_Chung", f"{sanitize_filename(title)}.md",
                    markdown.encode("utf-8"), "text/markdown")
                web_url, item_id = ref.web_url, ref.item_id
            except KhoTepError:
                pass  # DB copy still kept; kho tệp is best-effort
        doc = {"kind": kind, "title": title, "markdown": markdown,
               "web_url": web_url, "item_id": item_id, "fetched_at": str(int(time.time()))}
        if ma:   # SRS-249: tài liệu một người bán gửi (nhãn chưa chắc chắn); admin gửi → phiếu chắc chắn
            doc["nguoi_gui"] = ma
        project.docs = [d for d in project.docs if d.get("title") != title]  # re-ingest replaces
        project.docs.append(doc)
        self._projects.save(project)
        return doc

    def unit_type_for(self, prop: Property) -> UnitType | None:
        """The registered house model a listing is (by `unit_type` within its project)."""
        project = self.project_for(prop)
        if project is None:
            return None
        return project.find_unit_type(prop.fields.get("unit_type"))

    @staticmethod
    def _o_hoi_ke(conv: Conversation, missing: list[str]) -> str | None:
        """Ô hỏi lượt này: ô thiếu đầu tiên, TRỪ khi đó là ô vừa hỏi ở lượt trước mà khách chưa trả lời — khi ấy hỏi ý khác trước, ô
        đó lùi xuống cuối, quay lại sau (SRS-5.1zzzzzzz74; bắn thử 19/10 hỏi "ngang x dài trên sổ" 5 lượt liền khi khách lờ đi)."""
        # SRS-5.1zzzzzzz80 (chủ dự án: "khách lờ 2 lần thì để sau"): mỗi ô trong CỤM vừa hỏi mà lượt sau vẫn trống là một lần lờ — đếm
        # từng ô, không chỉ ô đầu cụm (bắn thử 20/10: câu sàn nằm giữa cụm, khách thấy 3 lần). Lờ lần 2 thì ô đó để sau bản nháp.
        for x in conv.cum_vua_hoi:
            if x in missing:
                conv.lo[x] = conv.lo.get(x, 0) + 1
        hoan = {x for x in missing if conv.lo.get(x, 0) >= 2 and conv.prop.hoan_duoc(x)}
        if hoan:
            conv.prop.hoan |= hoan
            missing = [x for x in missing if x not in hoan]
        # SRS-5.1zzzzzzz208 (bắn thử Cao Lỗ 26/10: hỏi giá 3 lần trong 6 lượt vì giá là sàn tối thiểu, khách trả lời ý khác thì lượt sau quay lại
        # giá): ô sàn (không để sau được) khách đã lờ một lần thì lùi xuống CUỐI — hỏi hết ý khác rồi mới hỏi lại.
        lui = [x for x in missing if not conv.prop.hoan_duoc(x) and conv.lo.get(x, 0) >= 1]
        if lui and len(lui) < len(missing):
            missing = [x for x in missing if x not in lui] + lui
        if len(missing) > 1 and missing[0] == conv.o_vua_hoi:
            # SRS-5.1zzzzzzz79: hỏi theo cụm — khách lờ cả cụm thì lùi CẢ CỤM xuống cuối, không hỏi tiếp ô cùng cụm.
            cum = set(conv.prop.cum_hoi(missing[0], missing))
            khac = [x for x in missing if x not in cum]
            missing = khac + [x for x in missing if x in cum] if khac else missing[1:] + missing[:1]
        conv.o_vua_hoi = missing[0] if missing else None
        conv.cum_vua_hoi = conv.prop.cum_hoi(conv.o_vua_hoi, missing)
        # Chỉ TÊN ô (không giá trị khách) — để truy được "bot hỏi lặp" từ journal (SRS-5.1zzzzzzz90: chat tester 20/10 hỏi một câu 3
        # lần mà không có gì cho biết lượt nào hệ thống chọn ô nào).
        log.warning("ô hỏi: %s · cụm: %s · lờ: %s · để sau: %s", conv.o_vua_hoi, conv.cum_vua_hoi,
                 {k: v for k, v in conv.lo.items() if v}, sorted(conv.prop.hoan))
        return conv.o_vua_hoi

    def conversation(self, user_key: str) -> Conversation:
        conv = self._conversations.get(user_key)
        if conv is None and self._convstore is not None:
            conv = self._convstore.load(user_key)  # restore a prior listing after restart
            if conv is not None:
                self._conversations[user_key] = conv
                self._dedup_basket(conv)  # SELF-HEAL: collapse duplicate mã căn from an old DB
        if conv is None:
            conv = Conversation(user_key=user_key, assistant=assign_assistant(user_key))
            self._conversations[user_key] = conv
        return conv

    def greeting(self, user_key: str) -> str:
        """Opening message for a brand-new seller: introduces the assistant and states this
        channel serves SELLERS only (buyers → 'AI Ơi Nhà Đất - Buyers'). Uses the same stable
        persona the conversation will use. The channel (CLI / Zalo webhook) decides WHEN to send
        it — typically on first contact, when the seller has no history yet."""
        return build_greeting(self.conversation(user_key).assistant.name)

    def is_new_conversation(self, user_key: str) -> bool:
        """True if this user has never exchanged a turn — the channel uses it to know whether to
        lead with `greeting()` (so a returning seller isn't greeted from scratch every restart)."""
        return not self.conversation(user_key).history

    def reset(self, user_key: str) -> None:
        """Reset all in-memory and database records for a specific user_key."""
        self._conversations.pop(user_key, None)
        if self._convstore is not None:
            self._convstore.reset(user_key)

    def _dedup_basket(self, conv: Conversation) -> None:
        """Collapse listings that share a (dự án, mã số căn) — a seller can't list the same
        căn twice. Keeps the FIRST of each and merges the others' non-empty fields + media into
        it. Heals baskets persisted BEFORE the unique-code invariant existed. Re-saves if it
        changed anything."""
        seen: dict[str, Listing] = {}
        survivors: list[Listing] = []
        changed = False
        for li in conv.listings:
            key = normalize_project_name(li.prop.fields.get("ma_so_can") or "") or None
            if key is not None:   # SRS-5.1zzzzzzz241 (OPEN-59): cùng căn mà một tin bán, một tin thuê là HAI tin, không gộp
                key += "|thue" if li.prop.is_rental else "|ban"
            if key is not None and key in seen:  # same mã số căn → duplicate căn → merge
                keep = seen[key]
                for k, v in li.prop.fields.items():
                    if not v:
                        continue
                    if not keep.prop.fields.get(k):
                        keep.prop.fields[k] = v
                    elif k == "du_an" and keep.prop.fields[k] != v:
                        # conflicting du_an (a mẫu-nhà name may have leaked in) → keep the one
                        # that is a REGISTERED project; a model name isn't a project.
                        if self._projects.get(v) is not None and self._projects.get(keep.prop.fields[k]) is None:
                            keep.prop.fields[k] = v
                have = {m.get("item_id") for m in keep.media}
                keep.media += [m for m in li.media if m.get("item_id") not in have]
                changed = True
                continue
            if key is not None:
                seen[key] = li
            survivors.append(li)
        if not changed:
            return
        conv.listings = survivors or [Listing()]
        if all(li.listing_id != conv.active_listing_id for li in conv.listings):
            conv.active_listing_id = conv.listings[-1].listing_id
        if self._convstore is not None:
            self._convstore.save(conv)  # reconciles the DB (deletes the dropped duplicate rows)

    @staticmethod
    def _listing_by_code(conv: Conversation, code: str | None, du_an: str | None = None) -> Listing | None:
        """An existing basket listing with this mã số căn (normalized-equal). Within ONE
        seller's basket the mã số căn is the unique key — a seller can't list the same căn
        twice — so we match by CODE ALONE (a drifting/mistyped du_an, e.g. a mẫu nhà name
        landing in the du_an field, must not spawn a duplicate)."""
        key = normalize_project_name(code or "")
        if not key:
            return None
        for li in conv.listings:
            lc = li.prop.fields.get("ma_so_can")
            if lc and normalize_project_name(lc) == key:
                return li
        return None

    def import_listings(self, user_key: str, rows: list[dict[str, str]]) -> int:
        """Bulk-create listings from parsed spreadsheet rows (each row = one property). A row
        whose mã số căn already exists in the basket UPDATES that căn instead of duplicating.
        Returns how many NEW listings were added. The fastest way to grow the rổ hàng."""
        conv = self.conversation(user_key)
        added = 0
        for row in rows:
            if not row:
                continue
            existing = self._listing_by_code(conv, row.get("ma_so_can"), row.get("du_an"))
            if existing is not None:
                existing.prop.update(row)  # idempotent — re-sending the same list won't dupe
                continue
            # Fill the empty starter listing first; a fresh one for each subsequent row.
            target = conv.active if self._listing_empty(conv.active) else conv.new_listing()
            target.prop.update(row)
            added += 1
        if self._convstore is not None and rows:
            self._convstore.save(conv)
        return added

    @staticmethod
    def _listing_empty(li: Listing) -> bool:
        return li.prop.loai_hinh is None and not li.prop.fields

    def import_price_list(
        self, user_key: str, media: list[FetchedMedia], caption: str | None = None,
    ) -> tuple[int, int, str, int, bool] | None:
        """Read a PRICE-LIST / inventory PDF (or image). The WHOLE list is kept as a grounded
        reference .md on the project; but only the căn the SELLER actually rao go into their
        basket — `caption` (their message sent with the file, e.g. "tôi bán 2 căn Cosmo Gen 2
        trong này") scopes the import. Registers the project + models. Returns
        (n_new, n_imported, du_an, n_in_list) if it WAS a price list, else None. Re-sending the
        same list UPDATES existing căn (n_new < n_imported), never duplicates."""
        data = self._provider.extract_media(
            [(m.data, m.media_type) for m in media],
            build_inventory_instruction(self.conversation(user_key).assistant.name),
            inventory_schema(),
        )
        if not data.get("la_bang_gia"):
            return None
        du_an = (data.get("ten_du_an") or "").strip()
        rows: list[dict[str, str]] = []
        for r in data.get("cac_can") or []:
            code = (r.get("ma_so_can") or "").strip() if isinstance(r, dict) else ""
            if not code:
                continue
            row = {"ma_so_can": code}
            if du_an:
                row["du_an"] = du_an
            if (mn := (r.get("mau_nha") or "").strip()):
                row["unit_type"] = mn
            if (dt := (r.get("dien_tich") or "").strip()):
                row["dien_tich"] = dt
            if (qc := (r.get("quy_cach_ban_giao") or "").strip()):  # SHARED handover spec (public)
                row["quy_cach_ban_giao"] = qc
            # Keep EVERY price the căn has — a căn may carry several package prices (Air / Max /
            # chưa NT). `gia` = primary for labels, `gia_goi` = full breakdown, plus one key per
            # package (gia_air, gia_max...) so nothing is dropped and each is queryable.
            primary, breakdown, per_package = self._unit_prices(r)
            if primary:
                row["gia"] = primary
            if breakdown and breakdown != primary:
                row["gia_goi"] = breakdown
            for k, v in per_package.items():
                if k != "gia":
                    row[k] = v
            rows.append(row)
        if not rows:
            return None
        n_in_list = len(rows)
        # "Nghi ngờ thì hỏi": canonicalize the project name FIRST so a variant/MẪU-NHÀ name lands
        # on the real project (one folder), then register — register_project stashes a clarifying
        # question in self._pending_name_concern when the name is a near-miss (mishearing) of an
        # existing project, which we drain into the reply below so AOND asks instead of forking.
        conv = self.conversation(user_key)
        conv.pending_name_note = ""
        if du_an:
            du_an = self._canonical_du_an(du_an)
            for r in rows:
                if r.get("du_an"):
                    r["du_an"] = du_an
        # Share the project + models (from the FULL list) so other sellers inherit them, and keep
        # a FAITHFUL grounded .md of the WHOLE price list (mã lô ↔ mẫu nhà ↔ giá) so the bot can
        # re-read it later ("2 căn Cosmo Gen 2 là căn nào?"). Built from the rows — no extra call.
        if du_an:
            self.register_project(du_an, voter=user_key)
            for ut_name in {r["unit_type"] for r in rows if r.get("unit_type")}:
                self.register_unit_type(du_an, ut_name, {}, voter=user_key)
            self._save_project_doc(du_an, kind="danh mục", title=f"danh mục {du_an}",
                                   markdown=self._catalog_markdown(du_an, rows), nguoi_gui=user_key)
            self._seed_inventory(du_an, rows, voter=user_key)
        conv.pending_name_note = self._drain_name_concern(conv)  # near-miss cùng vị trí → ask (empty if none)
        # The prices are the SELLER'S OWN reference — keep them (keyed by mã lô) so we can attach
        # a price when they later rao a căn. Sending a price list ≠ rao bán.
        for r in rows:
            conv.price_book[normalize_project_name(r["ma_so_can"])] = r
        # Attach the seller's price to any căn ALREADY in their rổ (they rao'd it before sending
        # the price list) — so those listings now carry the seller's own price.
        for li in conv.listings:
            pb = conv.price_book.get(normalize_project_name(li.prop.fields.get("ma_so_can") or ""))
            if pb:
                li.prop.update({k: v for k, v in pb.items() if k.startswith("gia") and v})
        # Populate the BASKET only with căn the seller EXPLICITLY says to rao (never auto-rao the
        # whole list just because a file was sent). No rao intent → nothing enters the rổ.
        selling, uncertain = self._inventory_scope(user_key, caption, rows)
        return self.import_listings(user_key, selling), len(selling), du_an, n_in_list, uncertain

    def _inventory_scope(
        self, user_key: str, caption: str | None, rows: list[dict[str, str]]
    ) -> tuple[list[dict[str, str]], bool]:
        """Which căn from the price list is the seller actually rao? A bảng giá is the WHOLE
        project's inventory. Returns (rows_to_rao, uncertain). GỬI FILE ≠ RAO: the basket is
        populated ONLY when the caption expresses an explicit RAO/BÁN intent for specific căn —
        no caption, or a lookup/question ("xem diện tích các căn trong đó"), imports NOTHING (the
        price list is still kept as reference). `uncertain` True when a rao intent is ambiguous."""
        if not caption or not caption.strip():
            return [], False   # a file with no words → not a rao intent → nothing into the rổ
        summary = "\n".join(
            f"- lô {r['ma_so_can']}: mẫu {r.get('unit_type', '?')}, giá {r.get('gia', '?')}"
            for r in rows)
        data = self._provider.extract(
            INVENTORY_SCOPE_SYSTEM,
            [Message("user", f'Người bán nhắn: "{caption.strip()}"\n\nBảng giá gồm:\n{summary}')],
            inventory_scope_schema(),
        )
        uncertain = bool(data.get("khong_chac"))
        if not data.get("co_y_rao"):   # sent as reference / a question, not to rao
            return [], uncertain
        if data.get("ban_tat_ca"):
            return rows, uncertain
        wanted = {normalize_project_name(str(c)) for c in (data.get("cac_ma_lo") or []) if c}
        keep = [r for r in rows if normalize_project_name(r["ma_so_can"]) in wanted]
        return keep, uncertain   # rao intent but no căn resolved → empty (ask, don't guess-all)

    @staticmethod
    def _unit_prices(can: dict) -> tuple[str, str, dict[str, str]]:
        """From an extracted price-list căn that may carry MULTIPLE package prices
        (`gia_goi`=[{ten_goi, gia}]) plus/or a single `gia`, return
        (primary, breakdown_display, per_package_keys) — nothing dropped. per_package keys are
        `gia_<slug>` (gia_air, gia_max, gia_chua_nt...) so each price is stored and queryable."""
        goi = [((str(g.get("ten_goi") or "").strip()), (str(g.get("gia") or "").strip()))
               for g in (can.get("gia_goi") or [])
               if isinstance(g, dict) and str(g.get("gia") or "").strip()]
        single = str(can.get("gia") or "").strip()
        per: dict[str, str] = {}
        for name, price in goi:
            slug = re.sub(r"\s+", "_", normalize_project_name(name)) if name else ""
            per["gia_" + slug if slug else "gia"] = price
        if single and "gia" not in per:
            per["gia"] = single
        breakdown = " · ".join(f"{name or 'giá'}: {price}" for name, price in goi) if goi else single
        primary = single or (goi[0][1] if goi else "")
        return primary, breakdown, per

    def _seed_inventory(self, du_an: str, rows: list[dict[str, str]], voter: str) -> None:
        """Populate the PROJECT's inventory (`Project.units`) from a price list — one unit per
        mã lô with its known attributes (mẫu nhà, giá, diện tích). This is the queryable
        substrate `aioi.inventory` reads; it GROWS later as sellers tell us more (vi_tri, huong,
        view...). Distinct from the seller's basket (what THEY rao)."""
        project = self._projects.get(du_an)
        if project is None:
            return
        voter = self._ma_phieu(voter)
        for r in rows:
            code = r.get("ma_so_can")
            if not code:
                continue
            # SHARED knowledge is the PHYSICAL/public reality — the catalog: which căn exist,
            # their mẫu nhà, diện tích. GIÁ is the SELLER'S OWN offer (each seller quotes their
            # own) → it does NOT belong in the shared inventory; it lives on the seller's basket.
            attrs: dict[str, str] = {}
            if r.get("unit_type"):
                attrs["mau_nha"] = r["unit_type"]
            if r.get("dien_tich"):
                attrs["dien_tich"] = r["dien_tich"]
            if r.get("quy_cach_ban_giao"):   # handover spec (thô/mặt tiền/nội thất Air-Max) — SHARED
                attrs["quy_cach_ban_giao"] = r["quy_cach_ban_giao"]
            project.upsert_unit(code, attrs, voter=voter)
        self._projects.save(project)

    @staticmethod
    def _catalog_markdown(du_an: str, rows: list[dict[str, str]]) -> str:
        """A faithful Markdown CATALOG (shared knowledge) — which mã lô exists, its mẫu nhà,
        diện tích, and its QUY CÁCH BÀN GIAO (xây thô + hoàn thiện mặt tiền; và có hoàn thiện nội
        thất / chọn gói Air-Max hay không). NO price: giá (kể cả giá từng gói) is each seller's
        OWN offer (kept on their basket), not shared."""
        lines = [f"# Danh mục căn — {du_an}", "",
                 "*(Kiến thức chung: mã lô ↔ mẫu nhà ↔ diện tích ↔ quy cách bàn giao. GIÁ (kể cả "
                 "giá từng gói) là của riêng từng người rao, không lưu ở đây.)*", "",
                 "| Mã lô/căn | Mẫu nhà | Diện tích | Quy cách bàn giao |", "|---|---|---|---|"]
        for r in rows:
            lines.append(f"| {r.get('ma_so_can','')} | {r.get('unit_type','')} | "
                         f"{r.get('dien_tich','')} | {r.get('quy_cach_ban_giao','')} |")
        return "\n".join(lines)

    def _map_columns(self, headers: list[str]) -> dict[str, str]:
        """{header → field slug}: deterministic aliases first, LLM for the rest (arbitrary sheets)."""
        mapping = bulk.auto_header_map(headers)
        unmapped = [h for h in headers if h not in mapping]
        if unmapped:
            data = self._provider.extract(
                build_column_map_system(unmapped),
                [Message("user", ", ".join(unmapped))],
                column_map_schema(),
            )
            used = set(mapping.values())
            for slug, header in data.items():
                if isinstance(header, str) and header.strip() in unmapped and slug not in used:
                    mapping[header.strip()] = slug
                    used.add(slug)
        return mapping

    def import_csv(self, user_key: str, text: str) -> int:
        """Bulk-import a CSV (deterministic + LLM-assisted column mapping for odd headers). SRS-5.1zzzzzzz544 (audit ECC chat Zalo P1-5):
        tối đa `bulk.TRAN_DONG_BANG_TINH` dòng — mỗi dòng một tin, cả rổ được ghi lại mỗi lượt."""
        rows = bulk.rows_from_mapping(text, self._map_columns(bulk.csv_headers(text)))
        if len(rows) > bulk.TRAN_DONG_BANG_TINH:
            log.warning("Bảng tính %d dòng — chỉ nhập %d dòng đầu", len(rows), bulk.TRAN_DONG_BANG_TINH)
            rows = rows[:bulk.TRAN_DONG_BANG_TINH]
        return self.import_listings(user_key, rows)

    def _duoc_nhap_bang_tinh(self, user_key: str) -> bool:
        """Ai được nhập rổ hàng từ bảng tính (SRS-5.1zzzzzzz544): ID thử, admin, môi giới đã duyệt (`duoc_nhap_bang_tinh` của kho). Không có kho
        Supabase (chạy CLI / thử cục bộ) → được."""
        if _la_id_thu(user_key):
            return True
        kiem = getattr(self._convstore, "duoc_nhap_bang_tinh", None)
        if kiem is None or not getattr(self._convstore, "is_configured", False):
            return True
        return bool(kiem(user_key))

    def import_from_url(self, user_key: str, url: str) -> int:
        """Import listings from a Google Sheets link, or a Drive/other link to a CSV/Excel file."""
        return self.import_csv(user_key, self._spreadsheet_text(url))

    def _spreadsheet_text(self, url: str) -> str:
        """Resolve a link to CSV text: Google Sheets → CSV export; Drive/other → fetch the
        file and decode (Excel via openpyxl, detected by the .xlsx zip magic 'PK')."""
        sheet = bulk.sheets_export_url(url)
        if sheet is not None:
            data, _ = fetch_raw(sheet)
            return data.decode("utf-8", "replace")
        data, _ = fetch_raw(url)
        if data[:2] == b"PK":  # .xlsx is a zip
            return bulk.xlsx_to_csv(data)
        return data.decode("utf-8-sig", "replace")  # CSV / text


    def _basket_block(self, conv: Conversation) -> str:
        """Make the bot aware of the WHOLE basket so it can disambiguate ("căn nào?")
        when the seller acts on 'a' listing. Empty for a single-listing seller."""
        if len(conv.listings) <= 1:
            return ""
        lines = []
        for i, li in enumerate(conv.listings, 1):
            mark = " (đang nói tới)" if li.listing_id == conv.active_listing_id else ""
            lines.append(f"{i}. {li.label()}{mark}")
        return (
            f"\nRỔ HÀNG CỦA KHÁCH — khách đang có {len(conv.listings)} căn:\n"
            + "\n".join(lines)
            + "\nKhi khách báo một hành động lên 'một căn' (đã bán, dừng bán, đổi giá, có khách...) "
            "mà CHƯA RÕ là căn nào trong danh sách trên, hãy HỎI LẠI 'căn nào ạ?' (nhắc địa chỉ "
            "để khách chọn) TRƯỚC khi xử lý. Nếu khách báo đã bán/cho thuê xong thì chúc mừng "
            "và xác nhận cập nhật.\n"
        )

    @staticmethod
    def _structured_shared_block(project: Project | None) -> str:
        """The STRUCTURED shared knowledge that lives on the Project object (NOT in the .md docs):
        project-wide facts (chủ đầu tư, vị trí, tiện ích...) + every MẪU NHÀ's specs (số tầng, số
        phòng, bố trí). Without this, both the reply memory AND the grounded-Q&A path miss the model
        details and AOND wrongly says 'em không tra cứu được mẫu Cosmo Gen 2'. Shared → reused by
        the next seller. Returns markdown sections (no wrapper), or '' if there's nothing."""
        if project is None:
            return ""
        sections: list[str] = []
        shared = project.facts()  # amenities + project-level attributes (chủ đầu tư, vị trí, cổng...)
        if shared:
            sections.append("### Thông tin CHUNG dự án\n" + "\n".join(f"- {l}" for l in shared))
        models = [ut for ut in project.unit_types if ut.specs]
        if models:
            lines = []
            for ut in models:
                facts = "; ".join(ut.facts())
                lines.append(f"- **{ut.name}**: {facts}" if facts else f"- **{ut.name}**")
            sections.append(
                "### MẪU NHÀ (áp dụng cho MỌI căn cùng mẫu — kiến thức chung, dùng lại được)\n"
                + "\n".join(lines))
        return "\n\n".join(sections)

    def _project_memory_block(self, project: Project | None, conv: "Conversation | None" = None) -> str:
        """The project knowledge the bot ALREADY HAS (price list the seller just shared + the
        pre-loaded phân lô / mẫu nhà docs) — injected every seller turn so AOND never 'forgets'
        the căn it just read and can RESOLVE a reference ('căn Cosmo', 'căn góc', 'căn lớn nhất')
        against real data instead of asking dumb questions or creating a junk listing."""
        if project is None:
            return ""
        sections: list[str] = []
        if (structured := self._structured_shared_block(project)):
            sections.append(structured)
        for d in project.docs_cho(conv.user_key if conv is not None else None):   # tài liệu chưa duyệt của người khác: không đọc (SRS-249)
            nhan = "" if la_chac_chan(d.get("nguoi_gui")) else NHAN_CHUA_CHAC   # SRS-5.1zzzzzzz555 (P1-6): bộ nhớ dự án cũng gắn nhãn nguồn
            sections.append(f'### {d.get("title", "tài liệu")}{nhan}\n{d.get("markdown", "")}')
        if not sections:
            return ""
        docs = "\n\n".join(sections)
        return (
            f"\n\n=== BỘ NHỚ DỰ ÁN '{project.name}' (em ĐÃ CÓ SẴN — KHÔNG hỏi lại thứ có ở đây) ===\n"
            + docs
            + "\n=== HẾT BỘ NHỚ ===\n"
            "- Khi khách hỏi về MỘT MẪU NHÀ ('mẫu Cosmo Gen 2', 'căn này mẫu gì') — hãy TRẢ LỜI "
            "NGAY từ mục MẪU NHÀ ở trên (số tầng, số phòng, bố trí...). Đây là kiến thức CHUNG em "
            "ĐÃ CÓ, KHÔNG phải 'tra cứu internet' — TUYỆT ĐỐI đừng nói 'em không tra cứu được'.\n"
            "CÁCH DÙNG BỘ NHỚ (bắt buộc):\n"
            "- Khi khách nhắc tới MỘT CĂN — kể cả mơ hồ ('căn Cosmo', 'căn góc', 'căn diện tích "
            "lớn nhất', 'căn view sông') — hãy TRA bảng giá + phân lô ở trên để biết ĐÓ LÀ MÃ LÔ "
            "NÀO, diện tích, địa chỉ, giá bao nhiêu. TUYỆT ĐỐI đừng hỏi lại thông tin đã có ở "
            "trên, đừng tạo căn rỗng/tin rác.\n"
            "- Đặc điểm dự án ('lớn nhất', 'góc', 'mặt tiền đường lớn', 'view'...) phải xét TRÊN "
            "TOÀN BỘ dự án trong phân lô — KHÔNG chỉ vài căn đang có trong rổ. Căn khớp CÓ THỂ là "
            "một căn CHƯA có trong rổ; đó là bình thường (khách đang rao thêm căn mới).\n"
            "- Nếu suy ra được nhưng CHƯA chắc 100% (vd không rõ có phải lô góc), hãy NÊU căn em "
            "nghĩ tới kèm dữ kiện (mã lô, diện tích, mặt tiền) rồi HỎI XÁC NHẬN ('...phải căn đó "
            "không ạ?'). Khi khách XÁC NHẬN, hãy THÊM đúng căn đó vào rổ (nếu chưa có) với mã lô + "
            "diện tích + mẫu + giá từ bộ nhớ, rồi đề xuất rao với mức giá đó.\n"
            "- Nếu bộ nhớ KHÔNG có đủ dữ kiện để xác định (vd phân lô không ghi diện tích/giá của "
            "căn đó), hãy nói THẲNG em chưa có dữ liệu đó và hỏi khách, TUYỆT ĐỐI không bịa số.\n"
        )

    @staticmethod
    def _seller_price_block(conv: Conversation) -> str:
        """The prices the SELLER already gave — injected into the reply so AOND KNOWS it has them
        and answers "giá căn X?" instead of lying "em chưa có giá / không đọc được file". Two
        sources, both the seller's OWN private prices: the uploaded price list (`price_book`) AND
        the căn already in their basket (a listing carries gia/gia_air/gia_max). The basket matters
        because `price_book` for a căn already rao'd may be gone after a restart while the listing's
        prices persist — without this AOND wrongly says it can't read the price file."""
        rows: dict[str, dict] = {}
        for row in conv.price_book.values():
            code = normalize_project_name(row.get("ma_so_can", ""))
            if code:
                rows[code] = dict(row)
        for li in conv.listings:  # basket listings carry the seller's own price too (persisted)
            f = li.prop.fields
            code = normalize_project_name(f.get("ma_so_can", ""))
            if not code or not any(f.get(k) for k in ("gia", "gia_goi", "gia_air", "gia_max")):
                continue
            rows.setdefault(code, {}).update({k: v for k, v in f.items()
                                              if (k.startswith("gia") or k in ("ma_so_can", "unit_type")) and v})
        if not rows:
            return ""
        lines = []
        for row in rows.values():
            code = row.get("ma_so_can", "")
            mau = f" ({row['unit_type']})" if row.get("unit_type") else ""
            gia = row.get("gia_goi") or row.get("gia") or "?"
            lines.append(f"- căn {code}{mau}: {gia}")
        return (
            "\n\n=== GIÁ ANH/CHỊ (người rao) ĐÃ GỬI (từ bảng giá) — em ĐÃ CÓ sẵn ===\n"
            + "\n".join(lines)
            + "\nĐây là GIÁ của CHÍNH người rao đang chat. Khi họ hỏi giá / hỏi 'giá 3 căn', hãy "
            "TRẢ LỜI NGAY bằng các giá trên. TUYỆT ĐỐI KHÔNG nói 'em chưa có giá', 'anh chưa báo "
            "giá', hay 'em không đọc được file' — em CÓ các giá này rồi.\n"
        )

    def handle(self, user_key: str, text: str, now: float | None = None) -> TurnResult:
        """Một lượt khách."""
        dau_luot = TRONG_LUOT_CHAT.set(True)
        try:
            return self._handle(user_key, text, now)
        finally:
            TRONG_LUOT_CHAT.reset(dau_luot)

    # SRS-5.1zzzzzzz555 (audit chat Zalo P1-15): cờ "bot đã nói" — lượt bị bỏ lời (khách chưa thấy) thì trả lại để lượt sau nói lại. Cờ việc đã làm
    # ngoài lời (đã báo admin, lọc khách…) giữ nguyên.
    CO_DA_NOI = ("_da_hoi", "_sau_da_hoi", "_pl_da_hoi", "_coc_da_hoi", "_phi_da_hoi", "_phi_da_bao", "_da_bao_dang")

    def chup_co_da_noi(self, uk: str) -> tuple[list, bool]:
        conv = self.conversation(uk)
        return ([(li, li.listing_proposed, {k: li.prop.fields.get(k) for k in self.CO_DA_NOI}) for li in conv.listings],
                uk in self._da_xin_sao)

    def tra_co_da_noi(self, uk: str, chup: tuple[list, bool], giu: tuple[str, ...] = ()) -> None:
        ds, xin_sao = chup
        for li, de_xuat, co in ds:
            li.listing_proposed = de_xuat
            for k, v in co.items():
                if k in giu:
                    continue
                if v is None:
                    li.prop.fields.pop(k, None)
                else:
                    li.prop.fields[k] = v
        if not xin_sao:
            self._da_xin_sao.discard(uk)
        if self._convstore is not None:
            try:
                self._convstore.save(self.conversation(uk))
            except Exception as e:  # noqa: BLE001
                log.warning("Trả cờ đã nói: lưu hụt (%s)", type(e).__name__)

    def _ai_xac_nhan_nghia(self, cau_hoi: str, trich: str, bot: str, khach: list[str]) -> bool | None:
        """SRS-5.1zzzzzzz530: AI trả lời MỘT câu có / không theo NGHĨA lời khách — dùng khi mã rủi ro (sổ riêng / chung, mặt tiền, hẻm xe hơi,
        ô pháp lý) vừa được ghi mà cụm trích không có dấu hiệu rõ. Thay lưới từ khoá bác AI (chủ dự án 20/11). None = không đọc được."""
        he = ("Em đọc tin khách nhắn cho môi giới nhà đất và trả lời ĐÚNG một câu hỏi có / không theo NGHĨA lời khách — không bắt chữ, "
              "khách nói bằng cách khác vẫn tính. Chỉ tính điều KHÁCH nói (hoặc khách đồng ý với câu môi giới vừa hỏi), không tính điều môi "
              "giới tự hỏi hay đoán.")
        nd = (f"Câu môi giới vừa hỏi: {bot or '(không có)'}\nCác tin khách gần đây:\n" + "\n".join(f"- {k}" for k in khach)
              + f"\nCụm được trích làm bằng chứng: {trich or '(trống)'}\n\nCâu hỏi: {cau_hoi}")
        r = self._provider.extract(he, [Message("user", nd)],
                                   {"type": "object", "properties": {"dung": {"type": "boolean"}}, "required": ["dung"]})
        v = r.get("dung") if isinstance(r, dict) else None
        log.warning("AI xác nhận nghĩa: %s → %s", cau_hoi[:60], v)
        return v if isinstance(v, bool) else None

    def _handle(self, user_key: str, text: str, now: float | None = None) -> TurnResult:
        now = now if now is not None else time.time()
        _XAC_NHAN_NGHIA.set(self._ai_xac_nhan_nghia)   # SRS-5.1zzzzzzz530: AI xác nhận nghĩa cho cổng mã rủi ro của lượt này
        conv = self.conversation(user_key)
        conv.do_luot = {}
        conv.vong_gop = conv.vong_mua = None
        so_token.bat_dau_luot()   # đếm token của lượt này cho tin phụ chế độ test (SRS-5.1zzzzzzz130)

        clean_text = text.strip()

        # Check if text contains a media/document URL (e.g. from Zalo or pasted link)
        url_match = re.search(r"https?://\S+", clean_text)
        if url_match:
            cand_url = url_match.group(0).rstrip(".,)>\"'")
            cand_lower = cand_url.lower()
            # 18/10/2026 (SRS-5.1zzzzzzz47): link Google Sheets / file .xlsx .csv dán vào chat cũng vào handle_link (nhập rổ hàng)
            # — trước đây chỉ link Drive mới tới được nhánh bảng tính.
            media_exts = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".pdf", ".xlsx", ".csv")
            is_media = (any(cand_lower.endswith(ext) for ext in media_exts) or "zadn.vn" in cand_lower
                        or "drive.google.com" in cand_lower or "docs.google.com/spreadsheets" in cand_lower)
            if is_media:
                caption = clean_text.replace(cand_url, "").strip() or None
                return self.handle_link(user_key, cand_url, now=now, caption=caption)
            # SRS-5.1zzzzzzz460: link trang web (tin rao nơi khác, trang dự án…) — đọc trang, gắn bản tóm tắt vào tin khách để lượt này
            # (bóc tách + trả lời) và các lượt sau đọc được như khách tự kể. Lời khách giữ nguyên ở `clean_text` cho các nhánh lệnh.
            text = text + self._doc_link_web(conv, cand_url)

        # Admin trả lời câu khách mua hỏi bằng lệnh "#mã: câu trả lời" (SRS-5.1zzzzzzz70) — cú pháp hệ thống tự đặt
        # trong tin nhắc (`notify_info_request_escalation`), không phải đoán ý khách; chỉ nhận từ Zalo ID của admin (CTV bỏ 28/10/2026).
        lenh = lenh_tra_loi(clean_text)
        la_nhan_vien = getattr(self._convstore, "la_nhan_vien", None)
        if lenh and la_nhan_vien is not None and la_nhan_vien(user_key):
            conv.history.append(Turn("user", text, now))
            reply = self._lenh_tra_loi_khach(*lenh)   # SRS-5.1zzzzzzz552: rõ một câu mới chuyển; câu lịch thì AI đọc có đồng ý không
            conv.history.append(Turn("assistant", reply, now))
            conv.last_ai_at = now
            return self._build_result(conv, reply, captured=[], now=now)

        truoc = next((t.at for t in reversed(conv.history) if t.role == "user"), None)
        conv.phien_moi = truoc is not None and now - truoc >= PHIEN_MOI_GIAY   # SRS-5.1zzzzzzz461
        conv.history.append(Turn("user", text, now))

        # Lượt AI đọc tin khách MỘT lần, trước mọi nhánh (SRS-5.1zzzzzzz55): xác nhận xoá, câu hỏi dự án, xin bản vẽ đều đọc từ
        # đây thay cho bộ dò từ khoá. Thao tác rổ hàng chỉ áp ở bước 1, sau khi đã chắc tin này là sửa rổ hàng.
        ke_hoach = self._lap_ke_hoach(conv, gop=True)
        tl = conv.y_luot.get("tra_loi_khach_hoi")
        if tl and getattr(self._convstore, "tra_loi_cau_hoi", None) is not None:
            conv.y_luot["da_tra_loi_khach"] = self._convstore.tra_loi_cau_hoi(tl["id"], tl["tra_loi"])

        # 0−. PENDING DESTRUCTIVE CONFIRMATION: a clear/bỏ/chỉ-giữ proposed last turn waits here.
        #     Apply it ONLY on an explicit yes; a "thôi/không" cancels; anything else (the seller
        #     moved on) also cancels safely and falls through to normal handling — never delete
        #     without a clear confirm.
        if conv.pending_destructive:
            if conv.y_luot.get("xac_nhan_xoa") == "dong_y":
                _changed, receipts = self._apply_pending_destructive(conv)
                ghi_su_that_cho(conv, ke_hoach)   # SRS-5.1zzzzzzz545: nhánh rẽ sớm không áp kế hoạch — mã sự thật hoãn (nếu có) vào căn đang nói
                reply = self._receipt_reply(conv, receipts) or self._cau_khach(conv, "da_cap_nhat_ro")
                conv.history.append(Turn("assistant", reply, now))
                conv.last_ai_at = now
                return self._build_result(conv, reply, captured=[], now=now)
            chi_an_anh = all(op.get("op") == "an_anh" for op in conv.pending_destructive)
            conv.pending_destructive = []  # not a clear yes → keep the basket intact
            if conv.y_luot.get("xac_nhan_xoa") == "tu_choi":
                ghi_su_that_cho(conv, ke_hoach)
                reply = self._cau_khach(conv, "giu_anh" if chi_an_anh else "giu_nguyen_ro")
                conv.history.append(Turn("assistant", reply, now))
                conv.last_ai_at = now
                return self._build_result(conv, reply, captured=[], now=now)
            # else: fall through and process this message normally (basket left untouched)

        # 0. FACTUAL QUESTION about the project ("diện tích lô 42?", "gói Max gồm gì?") → answer
        #    GROUNDED from the stored source .md, BEFORE any extraction — a question is NOT an
        #    edit to the basket, so it must not run listing extraction (else "lô 42 và 50" would
        #    be misread as adding 2 căn).
        q_project = self.project_for(conv.prop, conv)
        factual_q = bool(conv.y_luot.get("cau_hoi_du_an"))
        # A seller whose project has an INVENTORY is handled by the agent loop (section 2). For a
        # factual question we do NOT divert to `_answer_from_docs` — that's a historyless, focused
        # call, so a pronoun question ("mẫu nhà NÀY thế nào?", "bạn không tra ra sao?") loses its
        # referent and AOND wrongly says "em không tra cứu được". The agent loop answers it with
        # the conversation history + the structured memory (model specs) + the catalog tools.
        agent_project = q_project is not None and bool(q_project.units)
        if (q_project is not None and not agent_project
                and (q_project.docs_cho(conv.user_key) or conv.price_book) and factual_q):
            ghi_su_that_cho(conv, ke_hoach)
            reply = self._answer_from_docs(conv, q_project, text)
            conv.history.append(Turn("assistant", reply, now))
            conv.last_ai_at = now
            return self._build_result(conv, reply, captured=[], now=now)

        # 0b. A request to SEE a drawing / floor plan / render ("bản vẽ căn 24") is a MEDIA
        #     request, not a basket edit — answer with the model's stored drawing if we have it,
        #     else offer to get it. Handled BEFORE extraction so it can never mutate the basket
        #     (a mis-parse once pruned the rổ hàng from "bản vẽ căn 24").
        # SRS-5.1zzzzzzz354 (`lakeview` lượt 1, lúc có lúc không): "Em gửi căn nhà phố LakeView City, 5x20, … giá 27 tỷ" → AI điền `xin_xem_ban_ve`
        # (ô nhận theo ý AI từ Q5) → lượt bị cắt ở đây, TRƯỚC bước ghi ô, mất giá / loại nhà. Cùng lượt AI lập thao tác ghi ô (update / add có
        # fields) thì tin là KỂ CĂN, không phải xin bản vẽ thuần — đi đường thường. Kiểm cấu trúc đầu ra AI, không đọc chữ khách.
        if conv.y_luot.get("xin_xem_ban_ve") and not _ke_hoach_ghi_o(ke_hoach):
            ghi_su_that_cho(conv, ke_hoach)
            reply = self._media_request_reply(conv, q_project, text)
            conv.history.append(Turn("assistant", reply, now))
            conv.last_ai_at = now
            return self._build_result(conv, reply, captured=[], now=now)

        # 1. Silent planning: turn the seller's message into an ordered list of basket
        #    operations and execute them (returns the changed field names; structural receipts
        #    land on conv.last_receipts). SKIPPED when an agent-loop seller is asking a factual
        #    question — a question is NOT a basket edit, and running operations could misread it
        #    (e.g. "lô 42 và 50?") as adding căn. The agent loop answers it below.
        if agent_project and factual_q:
            captured = []
            ghi_su_that_cho(conv, ke_hoach)   # SRS-5.1zzzzzzz544: không áp thao tác thì mã sự thật hoãn (nếu có) vào căn đang nói như trước
        else:
            conv.bc_luot, conv.bo_luot = {}, []
            captured, conv.last_receipts = self._ap_dung_ke_hoach(conv, ke_hoach)
            if conv.y_luot.get("yeu_cau_viet"):   # SRS-5.1zzzzzzz218: lời dặn cách viết theo căn (khoá `_`, không vào ô tin / bản tin)
                self._nho_yeu_cau_viet(conv.prop, conv.y_luot["yeu_cau_viet"])
            if conv.y_luot.get("ngoai_vung"):   # khoá nội bộ `_` — theo căn qua lưu / nạp lại, không vào ô tin (fields_khach)
                conv.prop.fields["_ngoai_vung"] = conv.y_luot["ngoai_vung"]
                # Cùng một căn bị mở hai lần (bắn thử 209 KB1: lượt làm rõ "quận Đống Đa, Hà Nội" thành "add") — căn chưa trình bản
                # nháp trùng ĐÚNG tên đường và giá với căn vừa biết ngoài vùng là chính căn đó: ẩn theo (SRS-5.1zzzzzzz108).
                f0 = conv.prop.fields
                for li in conv.listings:
                    f = li.prop.fields
                    if (li is not conv.active and not li.listing_proposed and f.get("duong") and f.get("gia")
                            and f.get("duong") == f0.get("duong") and f.get("gia") == f0.get("gia")):
                        f["_ngoai_vung"] = conv.y_luot["ngoai_vung"]

            # 1a-destructive. A DESTRUCTIVE basket op (xóa hết / bỏ căn / chỉ giữ) is confirmed
            #    with a reply built from the REAL post-action state, so the words match the deed —
            #    never "đã xóa hết" while căn remain. Return immediately (no persona reply needed).
            receipt_reply = self._receipt_reply(conv, conv.last_receipts)
            if receipt_reply is not None:
                conv.history.append(Turn("assistant", receipt_reply, now))
                conv.last_ai_at = now
                return self._build_result(conv, receipt_reply, captured, now)

            # 1a-duyệt (SRS-5.1zzzzzzz47): tin từ chat chỉ lên web khi khách ĐỒNG Ý bản nháp — ghi / xoá dấu duyệt trên DB
            #     trước khi soạn lời, để câu "đã đăng" đọc đúng trạng thái mới.
            self._ghi_duyet_luot(conv)

            # 1a-ngã tư (18/10/2026, SRS-5.1zzzzzzz43): khách tả vị trí bằng ngã tư mà chưa nói phường → tra bảng giao lộ;
            #     ngã tư nằm trong đúng một phường thì điền phường, khỏi hỏi lại.
            if self._nga_tu and conv.prop.fields.get("gan_nga_tu") and not conv.prop.fields.get("phuong"):
                dia_ban = self._nga_tu(conv.prop.fields.get("gan_nga_tu"))
                if dia_ban:
                    if conv.prop.fields.get("quan"):
                        dia_ban.pop("quan", None)
                    captured = list(dict.fromkeys(list(captured) + conv.prop.update(dia_ban)))

            # 1a-phường dự án (21/10/2026, SRS-5.1zzzzzzz93): căn trong dự án mà khách chưa nói phường → phường của dự án trong kho vào
            #     CHÍNH ô tin. Trước đây chỉ kho ghi cột `ward` lúc lưu; ô `phuong` của bot vẫn trống nên bot tưởng thiếu phường, hỏi mãi
            #     và không ra bản nháp (bắn thử KB5 / KB2 21/10).
            tra_phuong = getattr(self._convstore, "phuong_theo_du_an", None)
            if tra_phuong is not None and conv.prop.fields.get("du_an") and not conv.prop.fields.get("phuong"):
                try:
                    with _do(conv, "du_an"):
                        p_du_an = tra_phuong(conv.prop.fields)
                except Exception as e:  # noqa: BLE001 — tra hỏng thì bot hỏi phường như cũ
                    log.warning("phuong_theo_du_an lỗi: %s", e)
                    p_du_an = None
                if p_du_an:
                    captured = list(dict.fromkeys(list(captured) + conv.prop.update({"phuong": p_du_an})))

            # 1a-địa danh (19/10/2026, SRS-5.1zzzzzzz60): ô phường / quận / đường AI vừa đọc → tên chuẩn trong kho (chữ trước, nghĩa
            #     sau; máy kiểm tên còn gần chữ khách). Không chắc thì giữ chữ khách.
            if self._dia_danh and captured:
                with _do(conv, "dia_danh"):
                    captured = list(dict.fromkeys(list(captured) + self._chuan_dia_danh(conv.prop, captured)))

            # 1a-số nhà (28/10/2026, SRS-5.1zzzzzzz236): khách cho số nhà / hẻm cụ thể mà chưa nói phường → tra phường TRƯỚC, không ra mới hỏi.
            if self._dia_danh:
                with _do(conv, "dia_danh"):
                    captured = list(dict.fromkeys(list(captured) + self._phuong_tu_dia_chi(conv, captured)))

            # 1a. A newly-captured address/project makes a listing's folder name readable — if it
            #     already has files stored under the old (id-only) folder, rename it to match.
            if captured:
                self._sync_media_folder(conv.active)

        # 1b/1c. LEARN project / model knowledge from a seller's CHAT ANSWER (not just from a file): mỗi điều khách tả về dự án / mẫu nhà
        #     là một PHIẾU theo hạng (SRS-5.1zzzzzzz249) — đủ phiếu mới vào kho chung, cũng là cách câu "hỏi xác minh" chốt được. Chỉ chạy
        #     ở lượt AI đọc là khách đang tả dự án (`mo_ta_du_an`), không thêm một lần gọi mỗi lượt. Trước bản này chỉ học khi dự án CHƯA có
        #     dữ kiện nào — nay dự án nguồn mogi luôn có sẵn dữ kiện nên điều kiện cũ làm bot không bao giờ học thêm.
        project = self.project_for(conv.prop, conv)
        du_an = conv.prop.fields.get("du_an")
        ut_name = conv.prop.fields.get("unit_type")
        if du_an and conv.y_luot.get("mo_ta_du_an"):
            self.register_project_from_text(text, project_name=project.name if project is not None else du_an, voter=user_key)
            if ut_name:
                self.register_unit_type_from_text(text, project_name=du_an, name=ut_name, voter=user_key)
            project = self.project_for(conv.prop, conv)  # reload for the block below

        # 1d. Buyer branch routing
        # 1d. Buyer branch routing
        if conv.role == "buyer" and conv.buyer_lead is not None:
            customer_pronoun = _detect_customer_pronoun(conv)
            next_field = conv.buyer_lead.next_question_field()
            if next_field:   # SRS-5.1zzzzzzz154: đếm câu hỏi nhu cầu — đủ MAX_CAU_HOI_MUA thì thôi hỏi (xem next_question_field)
                conv.buyer_lead.fields["_so_cau_hoi"] = str(_so_nguyen(conv.buyer_lead.fields.get("_so_cau_hoi")) + 1)
            if next_field in O_TU_VAN_MUA:   # SRS-5.1zzzzzzz116: câu tư vấn hỏi một lần — khách lờ thì lượt sau qua câu kế
                da = [x for x in (conv.buyer_lead.fields.get("_da_hoi") or "").split(",") if x]
                conv.buyer_lead.fields["_da_hoi"] = ",".join(sorted(set(da) | {next_field}))
            system = build_buyer_chat_system(conv.assistant.name, conv.buyer_lead, next_field)
            viec, can = self._viec_mua(conv, text)
            self._gan_ke_thua(can)   # SRS-5.1zzzzzzz283: căn trong dự án mang phần chung của dự án / mẫu nhà
            if getattr(self._convstore, "can_phu_hop", None) is not None:
                chua_ro = getattr(self._convstore, "ngan_sach_chua_ro", None)   # SRS-5.1zzzzzzz553: ngân sách thiếu đơn vị → hỏi lại, chưa tìm căn
                ns_chua_ro = bool(not can and chua_ro is not None and co_tieu_chi(conv.buyer_lead) and chua_ro(conv.buyer_lead))
                system += (khoi_can_cho_khach(can, not co_tieu_chi(conv.buyer_lead), ns_chua_ro) + khoi_viec_vua_ghi(viec)
                           + khoi_lich_dang_cho(conv.y_luot.get("lich_cho"), customer_pronoun, conv.assistant.name))
            system += khoi_nhu_cau(conv.buyer_lead, conv.nhu_cau_khac) if conv.nhu_cau_khac else ""   # SRS-5.1zzzzzzz286
            system += du_an_mua.khoi_du_an(conv.y_luot.get("du_an_mua"))   # SRS-5.1zzzzzzz184: dữ kiện dự án trong kho cho câu khách hỏi
            system += du_an_mua.khoi_du_an_khu(conv.y_luot.get("du_an_khu"))   # SRS-5.1zzzzzzz250: "quận X có dự án gì"
            system += du_an_mua.khoi_can_du_an(conv.y_luot.get("can_du_an"))   # SRS-5.1zzzzzzz250: căn còn bán trong một dự án
            if conv.so_nhan == SO_TU_VAN and (conv.y_luot.get("_doi_so") or not any(t.role == "assistant" for t in conv.history)):
                # SRS-5.1zzzzzzz210: lượt đầu ở số tư vấn — chào theo câu mẫu chỉ hỏi chuyện tìm mua / thuê (số ký gửi giữ lời chào hai lựa chọn).
                system += khoi_chao_tu_van(conv.assistant.name, cau_mau.cau("chao_tu_van", goi_toi_khach(customer_pronoun)[0], ten=conv.assistant.name))
            system += khoi_doi_so(self._viec_so_kia(conv))   # SRS-5.1zzzzzzz417
            if conv.y_luot.get("da_tra_loi_khach"):   # SRS-5.1zzzzzzz560: khách mua này cũng là chủ căn vừa được hỏi
                system += "\nEM VỪA CHUYỂN câu trả lời của khách về căn khách đang rao cho người mua đang hỏi: cảm ơn một câu ngắn, rồi mới tiếp chuyện tìm nhà.\n"
            uu_tien = (khoi_can_nguoi(conv) or khoi_phap_ly(conv, self._can_dang_noi(conv, can))   # SRS-5.1zzzzzzz178: một khối ưu tiên
                       or khoi_hoi_ve_mua(conv.hoi_ve_luot))   # SRS-5.1zzzzzzz212: phí / uy tín / định giá cũng có khối ở phía mua
            system += ((uu_tien + KHOI_MOT_UU_TIEN) if uu_tien else "") + khoi_xung_ho(customer_pronoun, conv.assistant.name, _xung_ho_doan(conv))   # một nguồn xưng hô cả hai phía (SRS-5.1zzzzzzz86)
            system += khoi_tin_tra_loi(conv.tin_tra_loi)   # SRS-5.1zzzzzzz270
            system = self._ghep_cau_chuan(system, conv) + self._khoi_danh_gia(conv)
            # Khách mua báo đã đủ thông tin căn đang xem (SRS-5.1zzzzzzz104) → xin chấm sao một lần.
            xin_sao = bool(conv.y_luot.get("xong_viec_mua") and can) and self._nen_xin_sao(conv)
            if xin_sao:
                system += KHOI_SAP_XIN_SAO
            if conv.vong_mua is not None:
                # SRS-5.1zzzzzzz380: bước 2 của vòng agent gộp phía mua — cùng cuộc hội thoại công cụ với bước ghi, đọc báo cáo sau khi áp.
                reply, tra = agent_gop.viet_mua(self, conv, system, next_field, viec, can, REPLY_MAX_TOKENS)
                can = can + [c for c in tra if c.get("id") not in {d.get("id") for d in can}]
            elif getattr(self._convstore, "can_phu_hop", None) is not None:
                # SRS-5.1zzzzzzz290: đường DỰ PHÒNG (vòng gộp lỗi → form Haiku đọc ý): lượt viết lời có công cụ tra (+ ghi hen_xem / hoi_chu_nha
                # khi form sót, SRS-292) — căn tra được vào `can` để lưới soát số / ảnh biết.
                reply, tra = agent_mua.chay(self, conv, system, REPLY_MAX_TOKENS)
                can = can + [c for c in tra if c.get("id") not in {d.get("id") for d in can}]
            else:
                reply = self._provider.reply(system, conv.messages(), max_tokens=REPLY_MAX_TOKENS)
            reply = reply.strip()
            if not reply:
                raise LoiTraLoi("lời gửi khách rỗng")
            reply = self._soat_hinh_thuc(conv, system, _bo_markdown(reply), can_mua=can)
            if next_field == CAU_MO_MUA:
                # SRS-5.1zzzzzzz335: câu hỏi mở — ý nào trong danh sách `y_con_thieu` thật sự có trong CÂU HỎI của lời bot thì ghi `_da_hoi` (lượt
                # sau không gợi lại); ý ngoài danh sách không ghi gì. Chỉ đọc lời bot, không đọc lời khách.
                hoi = " ".join(c for c in re.split(r"(?<=[.!?])\s+", bo_dau(reply).lower()) if "?" in c)
                chon = [o for o in conv.buyer_lead.y_con_thieu() if any(bo_dau(d) in hoi for d in Y_MO_DAU.get(o, ()))]
                if chon:
                    da = [x for x in (conv.buyer_lead.fields.get("_da_hoi") or "").split(",") if x]
                    conv.buyer_lead.fields["_da_hoi"] = ",".join(sorted(set(da) | set(chon)))
            if xin_sao:
                reply = self._gan_xin_sao(conv, reply)
            conv.history.append(Turn("assistant", reply, now))
            conv.last_ai_at = now
            return self._build_result(conv, reply, captured, now)

        # 2. Choose the reply mode (no word cap on the listing stages):
        #    - essentials still missing       -> <=30-word praise + 1 question (collecting)
        #    - "khá đầy đủ", not yet proposed -> draft the ad, ask "hấp dẫn chưa" (no fee)
        #    - draft already shown            -> react to approval & pivot to the fee (§V)
        customer_pronoun = _detect_customer_pronoun(conv)
        customer_is_em = _xung_tre(customer_pronoun)   # em / cháu: câu mẫu biến thể `_em` (SRS-5.1zzzzzzz214)

        # Căn ngoài vùng nhận tin (SRS-5.1zzzzzzz86, chủ dự án 20/10: chỉ TP.HCM, Bình Dương, Vũng Tàu, Long An, Tây Ninh, Đồng Nai):
        # nói khéo chưa nhận khu vực đó — không hỏi tiếp ô thiếu, không soạn tin, không đăng (kho ẩn tin, tin nhắc bỏ qua).
        if conv.prop.fields.get("_ngoai_vung"):
            system = (build_ngoai_vung_system(conv.assistant.name, conv.prop.fields["_ngoai_vung"])
                      + khoi_xung_ho(customer_pronoun, conv.assistant.name, _xung_ho_doan(conv)) + khoi_can_nguoi(conv) + khoi_phap_ly(conv, co_cong_cu=False))
            self._ghi_viec(conv, lambda: TrangThaiLuot(pha="ngoai_vung"), ["ngoai_vung"])
            reply = self._provider.reply(system, conv.messages(), max_tokens=REPLY_MAX_TOKENS).strip()
            if not reply:
                raise LoiTraLoi("lời gửi khách rỗng")
            # Cùng luật hình thức như mọi nhánh (SRS-5.1zzzzzzz108 — bắn thử 209: "Dạ, em rất tiếc…" ở nhánh này lọt vì bỏ qua bước kiểm).
            reply = self._soat_hinh_thuc(conv, system, _bo_markdown(reply))
            conv.history.append(Turn("assistant", reply, now))
            conv.last_ai_at = now
            return self._build_result(conv, reply, captured, now)

        o_truoc = conv.o_vua_hoi   # ô lượt trước hỏi — khách chưa trả lời mà hệ thống đổi ô thì dặn model đừng hỏi lại (SRS-5.1zzzzzzz208)
        next_field = self._o_hoi_ke(conv, conv.prop.missing_fields())
        thieu = conv.prop.missing_fields()   # sau _o_hoi_ke: ô khách lờ 2 lần đã để sau (SRS-5.1zzzzzzz80)
        cum_hoi = conv.prop.cum_hoi(next_field, thieu)   # SRS-5.1zzzzzzz79: các ô hỏi gộp một câu lượt này
        # Khách bảo đăng (SRS-5.1zzzzzzz86): đủ ô tối thiểu thì ra bản nháp 📋 thật ngay, ô còn lại hỏi sau khi duyệt; còn thiếu thì
        # hỏi đúng ô tối thiểu — bản trước prompt hỏi chuyện tự soạn "bài đăng" không 📋, hệ thống không ghi là bản nháp.
        xin_dang = bool(conv.y_luot.get("xin_dang") or conv.y_luot.get("xin_xem_tin")) and not conv.listing_proposed
        toi_thieu = conv.prop.thieu_toi_thieu() if xin_dang else []
        if xin_dang:   # SRS-5.1zzzzzzz105: một dòng mỗi lượt khách bảo đăng khi chưa có bản nháp — chỉ tên ô, không lời khách
            log.warning("Xin đăng: thiếu tối thiểu=%s", toi_thieu or "-")
        if xin_dang and not toi_thieu:
            conv.prop.hoan |= {x for x in thieu if conv.prop.hoan_duoc(x)}
        elif toi_thieu and next_field not in toi_thieu:
            next_field = toi_thieu[0]
            cum_hoi = [o for o in conv.prop.cum_hoi(next_field, thieu) if o in toi_thieu] or [next_field]
            conv.o_vua_hoi, conv.cum_vua_hoi = next_field, cum_hoi
        # SRS-5.1zzzzzzz359: bỏ nhánh SRS-215 ép lượt hỏi PHƯỜNG khi khách nói phường cũ bị chia — phường hệ thống tự tra, không hỏi khách.
        # Project awareness: if the listing's project is registered, inherit its verified
        # facts (and lightly confirm); if it's named but unknown, prompt the bot to acquire
        # knowledge (ask the seller / request a link); if no project, nothing.
        project_block = build_project_block(
            project,
            conv.prop.fields.get("du_an"),
            self.unit_type_for(conv.prop),
            conv.prop.fields.get("unit_type"),
        )
        phi_da_noi_truoc = bool(conv.prop.fields.get("_phi_da_bao"))   # SRS-5.1zzzzzzz355: lượt TRƯỚC đã báo phí / chính sách chưa
        if conv.hoi_ve_luot == "phi":   # SRS-5.1zzzzzzz212: lượt này bot báo phí (khối ưu tiên phí) — lượt duyệt sau không hỏi "biết phí chưa"
            conv.prop.fields["_phi_da_bao"] = "1"
        is_listing_post = conv.prop.summary_ready() or conv.listing_proposed or (xin_dang and not toi_thieu)
        trinh_nhap = False
        xin_sao = False
        khoi: list[str] = []   # SRS-5.1zzzzzzz314: tên khối hỏi / dữ kiện engine ghép lượt này — `_ghi_viec` gỡ khối thừa theo `viec_luot`
        # Đợt 4 (SRS-5.1zzzzzzz328, AU-09): khối HỎI ghép bằng dấu chỗ; `viec_luot` chọn MỘT việc rồi khối thừa bị gỡ (thay bằng phần dữ kiện của nó,
        # nếu có) và cờ "đã hỏi" của nó trả lại — câu hỏi đó để lượt sau. Bản trước ≥ 7 khối cùng tự nhận là "câu hỏi DUY NHẤT".
        hoi: dict[str, tuple[str, str, Callable[[], None] | None]] = {}

        def _hoi(ten: str, loi: str, khi_bo: str = "", hoan: Callable[[], None] | None = None) -> str:
            hoi[ten] = (loi, khi_bo, hoan)
            khoi.append(ten)
            return f"\x00{ten}\x00"
        if not is_listing_post:
            hoi_lai = bool(next_field and conv.lo.get(next_field, 0) >= 1)   # SRS-5.1zzzzzzz200: đừng nhắn trùng câu cũ
            o_bo_qua = o_truoc if o_truoc in thieu else None
            viec_o = None
            if next_field:
                f_tin = conv.prop.fields
                mo_ho = _dien_tich_mo_ho(conv.prop, next_field)
                viec_txt = viec_phieu(conv.prop, next_field, hoi_lai, o_bo_qua)
                if mo_ho:   # Q4 (d): hỏi đất hay nhà MỘT lần mỗi căn
                    f_tin["_dt_mo_ho_da_hoi"] = "1"

                def _hoan_hoi_o(mo_ho=mo_ho, f_tin=f_tin) -> None:
                    conv.o_vua_hoi, conv.cum_vua_hoi = None, []   # lượt này không hỏi ô nào — lượt sau không tính là khách lờ
                    if mo_ho:
                        f_tin.pop("_dt_mo_ho_da_hoi", None)
                viec_o = _hoi("hoi_o", viec_txt, "", _hoan_hoi_o)   # khi bị gỡ: việc của khối thắng (`viec_theo_khoi`, điền sau khi chọn)
            # 20/11/2026: prompt gọn là đường DUY NHẤT (gỡ phiếu cũ + công tắc AIOI_PROMPT_GON — "gọn thì dùng 1 bản thôi").
            system = lean_system_prompt_cho_luot(conv.assistant.name, conv.prop, next_field, project_block, viec=viec_o)
            system += khoi_xin_dang(toi_thieu, conv.prop)   # lượt hỏi ô: KHÔNG có khối ĐIỂM TIN (chủ dự án 02/11, SRS-5.1zzzzzzz336)
        elif not conv.listing_proposed:
            conv.listing_proposed = True
            trinh_nhap = True
            # SRS-5.1zzzzzzz200: ra bản nháp theo cổng tối thiểu thì ô còn thiếu để SAU khi khách duyệt, mỗi lượt một ô (không dồn
            # hỏi trước bản nháp, và không hỏi lại cùng một ô hai nơi).
            conv.prop.hoan |= {x for x in thieu if conv.prop.hoan_duoc(x)}
            system = build_listing_proposal_system(
                conv.assistant.name, conv.prop, project_block, customer_is_em=customer_is_em, xung_ho=customer_pronoun,
                toi=goi_toi_khach(customer_pronoun, conv.assistant.name)[1], yeu_cau_moi=conv.y_luot.get("yeu_cau_viet"),
            )
            system += khoi_su_that_can(conv.prop.fields, conv.vai_phi == SellerRole.CHU_NHA)   # SRS-5.1zzzzzzz320; vai một nguồn `vai_phi` (Đợt 4)
            # Chủ dự án 02/11 (SRS-5.1zzzzzzz336): điểm tin / hạng / cách tăng điểm CHỈ nói lúc ra tin — lượt ra bản nháp có khối, lượt hỏi ô không.
            if conv.hoi_ve_luot != "diem_tin":   # khách hỏi điểm thì khối đi cùng khối ưu tiên "diem_tin" (một lần)
                system += self._khoi_diem_tin(conv, now)
        else:
            web_tin = self._trang_thai_web(conv)
            if (web_tin is not None and web_tin.get("len_web") and conv.duyet_luot is None and not conv.prop.fields.get("_da_bao_dang")
                    and conv.prop.fields.get("_duyet_ban") and not cho_duyet_ban_nhap(conv)):
                # SRS-5.1zzzzzzz530 (audit luồng rao bán 20/11): chủ đã duyệt ở lượt trước nhưng tin chưa lên (thiếu phường — khách vừa cho tên
                # đường / admin vừa điền), lượt này tin mới lên. Trước đây cờ `_phi_da_hoi` / `_da_bao_dang` chỉ bật khi duyệt + lên web CÙNG lượt
                # → không bao giờ báo đăng, không hỏi phí, cả luồng sau đăng (xin ảnh, hỏi sau đăng, xin sao) chết. Coi lượt này là lượt báo đăng.
                conv.duyet_luot = "dong_y"
                log.warning("Tin đã duyệt từ trước, nay mới lên web — báo đăng ở lượt này")
            if web_tin is not None and conv.prop.fields.get("_da_bao_dang"):
                web_tin["da_bao_dang"] = True   # SRS-5.1zzzzzzz220: đã báo đăng tin ở lượt trước — không "xin phép đăng tin" lại mỗi lần "ok"
            # SRS-5.1zzzzzzz254: khách đã duyệt mà tin chưa hiển thị (hệ thống / admin đang hoàn tất — không phải thiếu ô khách bổ sung được)
            # → hẹn nhắc `len_web`; có hẹn thật thì bot mới được nói "tin hiển thị em nhắn".
            if (web_tin is not None and web_tin.get("len_web") is False and not web_tin.get("cho_duyet") and not web_tin.get("da_go")
                    and (not web_tin.get("thieu") or web_tin.get("phuong_bao_admin"))):
                hen = getattr(self._convstore, "hen_bao_len_web", None)
                web_tin["hen_bao_len_web"] = bool(hen is not None and hen(conv))
            system = build_fee_followup_system(
                conv.assistant.name, conv.prop, conv.vai_phi, project_block, web=web_tin,
                duyet=conv.duyet_luot, phi_da_bao=bool(conv.prop.fields.get("_phi_da_bao")), yeu_cau_moi=conv.y_luot.get("yeu_cau_viet"),
                goi=goi_toi_khach(customer_pronoun)[0],
                viet_lai_tin=_co_the_viet_lai_tin(conv, captured), xin_xem=bool(conv.y_luot.get("xin_xem_tin")),
            )
            system += khoi_su_that_can(conv.prop.fields, conv.vai_phi == SellerRole.CHU_NHA)   # SRS-5.1zzzzzzz320; vai một nguồn `vai_phi` (Đợt 4)
            len_web = bool(web_tin and web_tin.get("len_web"))
            if len_web and not any(t.role == "assistant" and "📋" in (t.content or "") for t in conv.history):
                # SRS-5.1zzzzzzz292 (bắn thử ban-thu-mua 29/10, hai lần liền): tin tạo NGOÀI chat đang hiển thị, chủ nhà trả lời câu khách mua kèm
                # thông tin mới → prompt "vừa cho khách xem bản tin" khiến bot rao "📋 Bản tin cập nhật" / hỏi "đăng luôn" cho tin đã lên web,
                # dù chưa từng gửi bản tin nào. Ô mới đã ghi thẳng vào tin đang hiển thị — nói ngắn đã cập nhật, không trình / không hỏi duyệt.
                conv.y_luot["_tin_dang_hien_ngoai_chat"] = True
                system += KHOI_TIN_DANG_HIEN_NGOAI_CHAT
                khoi.append("tin_dang_hien_ngoai_chat")
            if conv.duyet_luot == "dong_y" and len_web:
                conv.prop.fields["_phi_da_hoi"] = "1"   # lượt duyệt hỏi phí (hoi_phi) — lượt sau là lúc xin chấm sao
                if conv.hoi_ve_luot != "diem_tin":   # SRS-5.1zzzzzzz336: lượt báo tin đã lên — lúc ra tin, có khối ĐIỂM TIN
                    system += self._khoi_diem_tin(conv, now)
            if len_web and (conv.duyet_luot == "dong_y" or web_tin.get("da_bao_dang")):
                conv.prop.fields["_da_bao_dang"] = "1"
            # Hết việc của tin (tin đã lên web, đã hỏi phí ở lượt duyệt, lượt này khách không hỏi gì mới, không sửa tin — chỉ trả lời cụm
            # vừa hỏi, không còn ô để sau bản nháp).
            da_hoi = {x for x in (conv.prop.fields.get("_sau_da_hoi") or "").split(",") if x}
            o_hoan = conv.prop.cau_hoi_sau_ra_tin()   # ô khách lờ 2 lần trước bản nháp: prompt (hoi_sau) hỏi lại lượt này, một lần
            if o_hoan and len_web and conv.prop.fields.get("_phi_da_hoi") == "1" and conv.duyet_luot is None:
                da_hoi.add(f"hoan:{o_hoan}")
                conv.prop.fields["_sau_da_hoi"] = ",".join(sorted(da_hoi))
            # SRS-5.1zzzzzzz295: căn đã cọc → hỏi giá chốt / tiền cọc / ngày cọc / hạn công chứng (mỗi lượt một ô, mỗi ô một lần), thay cụm hỏi
            # sau đăng. SRS-5.1zzzzzzz456: căn đã bán / đã cho thuê (tin đã rời web) → chỉ hỏi giá chốt — dữ liệu giá thật cho LQC 4.3/4.4.
            o_coc = None
            tt = conv.active.status
            o_giao_dich = O_COC if (len_web and tt == "đã cọc") else ((O_GIA_CHOT,) if tt in ("đã bán", "đã cho thuê") else ())
            if (o_giao_dich and conv.duyet_luot is None and conv.hoi_ve_luot is None
                    and set(captured) <= (O_SAU_DANG | set(O_COC))):
                coc_da_hoi = {x for x in (conv.prop.fields.get("_coc_da_hoi") or "").split(",") if x}
                o_coc = next((k for k in o_giao_dich if not conv.prop.fields.get(k) and k not in coc_da_hoi), None)
                if o_coc:
                    coc_cu = conv.prop.fields.get("_coc_da_hoi")
                    conv.prop.fields["_coc_da_hoi"] = ",".join(sorted(coc_da_hoi | {o_coc}))
                    system += _hoi("hoi_coc", khoi_hoi_coc(o_coc, conv.prop, tt), hoan=lambda cu=coc_cu: _dat_co(conv.prop.fields, "_coc_da_hoi", cu))
            sau_dang = (len_web and conv.prop.fields.get("_phi_da_hoi") == "1" and conv.duyet_luot is None
                        and conv.hoi_ve_luot is None and set(captured) <= O_SAU_DANG and not o_hoan and not o_coc)
            # Xin chấm sao (SRS-5.1zzzzzzz104, chủ dự án 21/10): lượt đầu hết việc; mỗi khách một lần (kho quyết).
            xin_sao = sau_dang and self._nen_xin_sao(conv)
            # Hỏi thêm sau khi tin lên web (SRS-5.1zzzzzzz116): từ lượt SAU lượt xin sao (giữ đúng lúc xin sao chủ dự án chốt), lượt khách
            # chấm sao thì chỉ cảm ơn; mỗi lượt MỘT cụm, mỗi cụm MỘT lần (`_sau_da_hoi`, lưu cùng tin).
            if sau_dang and not xin_sao and not conv.y_luot.get("danh_gia"):
                cum_sau, kq_ss = self.cum_sau_ke(conv.active, da_hoi)
                if cum_sau:
                    # SRS-5.1zzzzzzz178: mỗi lượt MỘT ô (không hỏi gộp cụm) — ghi "sau:<ô>" để lượt sau tới ô kế của cùng cụm.
                    # Cụm xin ảnh (SRS-5.1zzzzzzz420) ghi theo mã cụm: hai lần xin cùng một ô ảnh.
                    sau_cu = conv.prop.fields.get("_sau_da_hoi")
                    khoi_sau, moc_sau = self.khoi_cum_sau(conv.active, cum_sau, kq_ss)
                    conv.prop.fields["_sau_da_hoi"] = ",".join(sorted(da_hoi | {moc_sau}))
                    system += _hoi("hoi_sau_dang", khoi_sau, hoan=lambda cu=sau_cu: _dat_co(conv.prop.fields, "_sau_da_hoi", cu))
                    log.warning("Hỏi sau đăng: cụm %s", cum_sau[0])

        # SRS-5.1zzzzzzz426 / 435 (LQC mảng Pháp lý): chủ vừa nói loại giấy / chưa hoàn công → hỏi câu theo sau MỘT lần ngay lượt này
        # (`_pl_da_hoi`, câu do `LOAI_PHAP_LY` quyết); `viec_luot` gỡ khối thì trả cờ, lượt sau hỏi.
        o_pl = None if trinh_nhap else conv.prop.o_phap_ly_hoi_ngay()
        if o_pl:
            pl_cu = conv.prop.fields.get("_pl_da_hoi")
            conv.prop.fields["_pl_da_hoi"] = ",".join(sorted({x for x in (pl_cu or "").split(",") if x} | {o_pl}))
            system += _hoi("hoi_phap_ly", khoi_hoi_phap_ly(o_pl, conv.prop), hoan=lambda cu=pl_cu: _dat_co(conv.prop.fields, "_pl_da_hoi", cu))

        # Tra địa danh (SRS-5.1zzzzzzz60): dữ kiện xã / phường mới — không còn câu hỏi xác nhận tên đường (SRS-5.1zzzzzzz366: hệ thống tự áp tên).
        with _do(conv, "dia_danh"):
            system += khoi_dia_danh(self._dia_danh, conv.prop.fields, None if is_listing_post else next_field)
            if conv.y_luot.get("_phuong_vua_tra"):   # SRS-5.1zzzzzzz236: phường hệ thống vừa tra theo số nhà / hẻm — báo một lần, không hỏi
                system += (f'\n\nPHƯỜNG HỆ THỐNG VỪA TRA (khách CHƯA nói): theo số nhà / hẻm trong địa chỉ, nhà thuộc {conv.y_luot["_phuong_vua_tra"]}. '
                           "Báo khách nhà thuộc phường này, sai thì khách báo lại.\n")
            if not is_listing_post:
                k_da = self._khoi_hoi_du_an(conv)   # SRS-5.1zzzzzzz181: kho có đúng một dự án cùng đường → hỏi xác nhận MỘT lần
                if k_da.strip():   # Q4 (b): gỡ thì trả cờ — hỏi ở lượt sau, vẫn một lần
                    system += _hoi("hoi_du_an", k_da, hoan=lambda: conv.prop.fields.pop("_goi_y_du_an", None))
        if conv.y_luot.get("tach_ban_thue"):   # SRS-5.1zzzzzzz241 (OPEN-59 a)
            loai = "CHO THUÊ" if conv.y_luot["tach_ban_thue"] == "thue" else "BÁN"
            dk_tach = (f"\nHỆ THỐNG VỪA MỞ THÊM MỘT TIN {loai} cho CÙNG căn này (khách muốn vừa bán vừa cho thuê): hai tin, hai giá riêng, chung "
                       "căn. Báo khách em lên cả hai tin")
            system += _hoi("tach_ban_thue", dk_tach + f"; tin nào chưa có giá thì việc lượt này (thay {NHAN_VIEC_LUOT}) là hỏi giá đó "
                           f"({'giá thuê theo tháng' if loai == 'CHO THUÊ' else 'giá bán'}).\n", dk_tach + ".\n")
        if conv.y_luot.get("da_xac_nhan_con_ban"):   # SRS-5.1zzzzzzz295
            system += "\nCHỦ NHÀ VỪA XÁC NHẬN CĂN CÒN BÁN / CÒN CHO THUÊ (em đã ghi, tin vẫn hiển thị). Cảm ơn ngắn, nói tin vẫn đang chào khách.\n"
        if conv.y_luot.get("da_tra_loi_khach"):
            system += ("\nEM VỪA CHUYỂN câu trả lời của anh/chị cho khách mua đang hỏi (hệ thống báo khách ngay). Cảm ơn ngắn gọn, "
                       "nói em đã báo khách rồi, rồi mới tiếp chuyện tin rao.\n")

        # Bề ngang căn hay độ rộng đường (SRS-5.1zzzzzzz96, chủ dự án 21/10: "có cho hỏi"): lượt này vừa ghi ô bề ngang mà chưa có
        # hai chiều lô để đối chiếu (`_mot_cum_mot_o` không kiểm được) → hỏi lại MỘT lần cho chắc. Bóc tách đọc là ngang căn (`_so_ngang`,
        # SRS-5.1zzzzzzz493) thì không hỏi — bước viết không còn tự quyết.
        # Q4 (a): một lần mỗi căn; bị gỡ (việc khác thắng) thì trả cờ và đánh dấu `_mt_cho_hoi` — lượt sau hỏi dù khách không nhắc lại mặt tiền.
        f_mt = conv.prop.fields
        # SRS-5.1zzzzzzz519 (chat thử 17/11: khách "ngang 4 dài 16" mà bot vẫn hỏi số 4 là ngang căn hay hẻm): `_hai_chieu_lo` chỉ thấy dạng
        # "4x16" trong ô chữ, còn AI bóc "ngang 4 dài 16" thành hai số `mat_tien` + `dai_m` (SRS-409). Đã có chiều dài lô thì con số ngang là
        # của căn — không hỏi.
        if ("mat_tien" in captured or f_mt.get("_mt_cho_hoi")) and f_mt.get("mat_tien") and not _hai_chieu_lo(f_mt) and not f_mt.get("dai_m") \
                and not f_mt.get("_mt_da_hoi") and f_mt.get("_so_ngang") != "ngang_can":
            f_mt["_mt_da_hoi"] = "1"
            f_mt.pop("_mt_cho_hoi", None)
            system += _hoi("mat_tien", khoi_hoi_mat_tien(f_mt.get("mat_tien", "")),
                           hoan=lambda: (f_mt.pop("_mt_da_hoi", None), f_mt.__setitem__("_mt_cho_hoi", "1")))

        # SRS-5.1zzzzzzz500 (chủ dự án 16/11: "môi giới 20 năm nghe là biết vô lý"): số liệu của căn tự mâu thuẫn (ngang × dài khác diện
        # tích đất, tổng sàn lớn hơn đất × số tầng, "mặt tiền" mà số nhà có "/") → hỏi lại MỘT lần mỗi chỗ lệch, lượt thu thập. Code tính.
        if not is_listing_post:
            lech = so_lieu_lech(f_mt)
            if lech:
                ma_lech, da_lech = lech[0], str(f_mt.get("_lech_da_hoi") or "")
                f_mt["_lech_da_hoi"] = ",".join(x for x in (da_lech, ma_lech) if x)
                system += _hoi("so_lech", khoi_so_lech(lech[1]), hoan=lambda: f_mt.__setitem__("_lech_da_hoi", da_lech))

        # SRS-5.1zzzzzzz301: khối chào chỉ khi khách CHƯA đưa thông tin nào (ô tin trống) hoặc lượt đọc ý thấy khách chỉ chào — thử bằng quota CLI
        # 30/10, Haiku đọc nhầm "nếu khách chỉ chào" và tự giới thiệu kiểu máy dù khách đã nói nhu cầu ngay tin đầu.
        mo_lai = bool(conv.y_luot.get("_mo_lai"))   # SRS-5.1zzzzzzz461: khách mở lại cuộc chat ở số ký gửi, chuyện trước là tìm mua
        if (not is_listing_post and (conv.y_luot.get("_doi_so") or mo_lai or not any(t.role == "assistant" for t in conv.history))
                and (not conv.prop.fields_khach() or conv.y_luot.get("tha_tim") == "chao")):
            system += khoi_chao_lan_dau(conv.assistant.name, cau_mau.cau("chao_lan_dau", goi_toi_khach(customer_pronoun)[0], ten=conv.assistant.name))
        system += khoi_doi_so(self._viec_so_kia(conv), mo_lai=mo_lai)   # SRS-5.1zzzzzzz417
        system = self._ghep_cau_chuan(system + khoi_xung_ho(customer_pronoun, conv.assistant.name, _xung_ho_doan(conv)), conv) + self._khoi_danh_gia(conv)
        system += khoi_mo_dau_vua_dung(conv)   # SRS-5.1zzzzzzz301
        if xin_sao:
            system += _hoi("xin_sao", KHOI_SAP_XIN_SAO)

        # Khối ưu tiên theo điều khách HỎI — lượt AI lập thao tác đọc theo nghĩa (conv.hoi_ve_luot, SRS-5.1zzzzzzz54); bản trước
        # dò từ khoá ("chi phí" nào cũng thành hỏi phí). Con số phí theo vai từ _fee_hint, không viết tay.
        hoi_ve_khoi = ""
        if conv.hoi_ve_luot == "phi" and phi_da_noi_truoc:
            # SRS-5.1zzzzzzz355 (`srd_phi` lượt 9 dán lại gần nguyên lượt 8): khối dưới lượt nào cũng dặn "nói cho ĐỦ các ý chính sách" — không
            # biết lượt trước đã nói, nên khách hỏi tiếp ("anh là chính chủ, vậy phí bao nhiêu") thì bot đọc lại cả bài. Dữ kiện có sẵn (cờ
            # `_phi_da_bao`), không đọc chữ khách: chính sách đã nói thì lượt này chỉ đáp đúng điều vừa hỏi.
            hoi_ve_khoi = (
                "\n\n=== ƯU TIÊN LƯỢT NÀY — KHÁCH HỎI TIẾP VỀ PHÍ (chính sách gửi bán EM ĐÃ NÓI ở lượt trước): ===\n"
                "Các ý chính sách (miễn phí đăng, phí cố định không bớt, hợp đồng, không độc quyền, không chia hoa hồng) khách đã nghe. Việc lượt "
                "này: đáp đúng điều khách vừa hỏi. "
                "Con số phí chỉ lấy từ dòng VAI NGƯỜI RAO / câu mẫu báo phí bên dưới. Sau đó nối lại nội dung căn đang trao đổi.\n"
                + ((_fee_hint(conv.vai_phi) + "\n") if _fee_hint(conv.vai_phi) else "")
                + ((khoi_bao_phi(conv.vai_phi, conv.prop.is_rental, goi_toi_khach(customer_pronoun)[0]) + "\n")
                   if muc_phi(conv.vai_phi, conv.prop.is_rental) else "")
            )
        elif conv.hoi_ve_luot == "phi":
            hoi_ve_khoi = (
                "\n\n=== ƯU TIÊN LƯỢT NÀY — KHÁCH HỎI VỀ PHÍ / CHÍNH SÁCH GỬI BÁN: ===\n"
                # SRS-5.1zzzzzzz318 (chủ dự án 01/11: ĐỦ 4 ý chính sách, giọng theo khuôn anh Luận — bản đầu đọc cả khối như điều khoản, giám khảo
                # chấm 2/5). Phiếu lượt không có BUSINESS_CONTEXT nên dữ kiện chính sách đi kèm khối này. Giọng do GIONG, không dặn thêm ở đây.
                "Việc lượt này: đáp điều khách vừa hỏi, rồi nói lướt các ý còn lại của CHÍNH SÁCH GỬI BÁN dưới (cả ý không chia hoa hồng, dù "
                "khách là chủ nhà) — gói trong một câu nói chuyện, nối bằng \"còn\" / \"và\". Con số phí chỉ nói khi khách hỏi mức phí (bao "
                "nhiêu, tính sao), lấy đúng câu mẫu báo phí / dòng VAI NGƯỜI RAO dưới; khách hỏi ý khác (độc quyền, hợp đồng, xin bớt) thì không "
                "đọc lại câu báo phí. "
                "Sau đó nối lại nội dung căn đang trao đổi.\n"
                + CHINH_SACH_PHI + "\n"
                + ((_fee_hint(conv.vai_phi) + "\n") if _fee_hint(conv.vai_phi) else "")
                + ((khoi_bao_phi(conv.vai_phi, conv.prop.is_rental, goi_toi_khach(customer_pronoun)[0]) + "\n")
                   if muc_phi(conv.vai_phi, conv.prop.is_rental) else "")
            )
        elif conv.hoi_ve_luot == "uy_tin":
            hoi_ve_khoi = (
                "\n\n=== ƯU TIÊN LƯỢT NÀY — KHÁCH HỎI VỀ UY TÍN / CÔNG TY: ===\n"
                # SRS-5.1zzzzzzz536: khối cũ là ba gạch nói sẵn → model đọc đủ ba như kịch bản ("nền tảng công nghệ…", "bảo mật tuyệt đối…").
                "Khách hỏi bên em là ai hoặc lo bị lừa. Đáp như người thật, một hai câu, chọn đúng điều khách lo (không đọc hết dữ kiện): "
                f"bên em là AI Ơi Nhà Đất ({SITE_HOST}), đăng tin và đưa tới người đang tìm nhà; số điện thoại của khách không đưa ai; "
                "chỉ thu phí khi giao dịch thành công, không thu trước đồng nào.\n"
            )
        elif conv.hoi_ve_luot == "link_web":
            # Câu "tin đã lên web" do trạng thái THẬT quyết (khoi_trang_thai_web, SRS-5.1zzzzzzz44) — tin chưa ra bản nháp thì
            # chắc chắn chưa hiển thị.
            web = self._trang_thai_web(conv) if is_listing_post else {"len_web": False, "chua_ban_nhap": True}
            hoi_ve_khoi = (
                "\n\n=== ƯU TIÊN LƯỢT NÀY — KHÁCH HỎI VỀ LINK HOẶC CÁCH ĐĂNG TRÊN WEB: ===\n"
                "Khách vừa hỏi link bài đăng, xem tin ở đâu hoặc tin trên web hiển thị ra sao. Trả lời theo trạng thái thật của tin:\n"
                + khoi_trang_thai_web(web, conv.prop.is_rental)[1] + "\n"
            )
        elif conv.hoi_ve_luot == "tinh_hinh_ban":
            web = self._trang_thai_web(conv) if is_listing_post else {"len_web": False}
            hoi_ve_khoi = khoi_tinh_hinh_ban(self._tinh_hinh_tin(conv), bool(web and web.get("len_web")))
        elif conv.hoi_ve_luot == "kha_nang_ban":   # SRS-5.1zzzzzzz564: hệ thống tra giá sẵn, khỏi thêm một vòng gọi model
            from .dinh_gia import dinh_gia_tham_khao_tool, gia_can_dang_noi
            web = self._trang_thai_web(conv) if is_listing_post else {"len_web": False}
            hoi_ve_khoi = khoi_kha_nang_ban(
                dinh_gia_tham_khao_tool(self, conv, project, {"gia_chu_dinh_ban": gia_can_dang_noi(conv, self)}),
                self._tinh_hinh_tin(conv) if web and web.get("len_web") else None, bool(conv.prop.is_rental),
                "nhà mặt tiền hay trong hẻm, hẻm rộng cỡ nào" if "lo_gioi_hem" in conv.prop.core_fields() and not conv.prop.fields.get("lo_gioi_hem")
                else "" if conv.prop.is_rental or loai_phap_ly(conv.prop.fields) else "căn đang có loại giấy tờ gì")
        elif conv.hoi_ve_luot == "diem_tin":   # SRS-5.1zzzzzzz336: khách tự hỏi điểm / hạng / lên Top — lượt ngoài lúc ra tin có số để trả lời
            hoi_ve_khoi = ("\n\n=== ƯU TIÊN LƯỢT NÀY — KHÁCH HỎI ĐIỂM TIN / HẠNG / LÊN TOP: ===\n"
                           "Trả lời đúng điều khách hỏi bằng số ở khối ĐIỂM TIN ngay dưới, không hứa lên Top.\n" + self._khoi_diem_tin(conv, now))
        elif conv.hoi_ve_luot == "dinh_gia":   # SRS-5.1zzzzzzz325: dự án có giá rao gộp thì nêu khoảng đó, không có thì lời cũ
            hoi_ve_khoi = khoi_dinh_gia((project.goc or {}).get("giá rao bán thị trường") if project is not None and not conv.prop.is_rental else None)
            # SRS-5.1zzzzzzz429: có căn cùng loại đang rao gần → trả lời bằng kho + nhận xét nhẹ (SRS-5.1zzzzzzz431: mọi tin trong kho tính).
            kq_gia = so_sanh.can_gan(self._convstore, getattr(conv.active, "listing_id", None))
            k_gia = so_sanh.khoi_tra_loi_gia(kq_gia)
            if k_gia:
                hoi_ve_khoi = k_gia
        # SRS-5.1zzzzzzz178: MỘT khối ưu tiên mỗi lượt, theo thứ tự cần người > pháp lý > ngoài việc > hỏi về (phí / uy tín / link / tình hình /
        # định giá); có khối ưu tiên thì không hỏi ô kế. Không có thì mới tới việc lượt thường (hỏi ô kế, giọng theo `GIONG`).
        uu_tien = ""
        for ten_ut, lay in (("kich_hoat_mg", lambda: khoi_kich_hoat_mg(conv.y_luot.get("kich_hoat_mg"))),   # SRS-5.1zzzzzzz524
                            ("can_nguoi", lambda: khoi_can_nguoi(conv)), ("phap_ly", lambda: khoi_phap_ly(conv, self._can_cua_chu(conv))),
                            ("loc_khach", lambda: khoi_loc_khach(conv.y_luot.get("loc_khach"), conv.y_luot.get("khach_gt"),
                                                                   conv.y_luot.get("bao_mua_ok", True))),   # SRS-5.1zzzzzzz521 / 553
                            ("ngoai_viec", lambda: khoi_ngoai_viec(conv)), ("hoi_ve", lambda: hoi_ve_khoi),
                            ("hoi_trung_ten", lambda: self._khoi_hoi_trung_ten(conv))):   # cùng thứ tự / cùng ngắt sớm như chuỗi `or` cũ
            note_cu = conv.pending_name_note
            uu_tien = lay()
            if uu_tien:
                break
        # SRS-5.1zzzzzzz207: bỏ khối khen theo lượt; giọng nay chỉ ở khối `GIONG` (SRS-480 / 486).
        if uu_tien and ten_ut == "hoi_trung_ten":   # khối hỏi: gỡ (khách bảo đăng / căn nào thắng) thì giữ câu hỏi cho lượt sau
            system += _hoi(ten_ut, uu_tien + KHOI_MOT_UU_TIEN, hoan=lambda cu=note_cu: setattr(conv, "pending_name_note", cu))
        elif uu_tien:
            khoi.append(ten_ut)
            system += uu_tien + KHOI_MOT_UU_TIEN
        # SRS-5.1zzzzzzz307 (B2 bước 2): công tắc AGENT_BAN bật → ba khối dữ liệu dưới thành công cụ model tự tra (agent_ban, thân công cụ là
        # chính ba hàm này); prompt chỉ còn một dòng báo có dữ liệu gì. Lượt không có dữ liệu nào để tra (ba khối đều rỗng) → không mở vòng công
        # cụ, viết như cũ (khỏi tốn lượt gọi model vô ích).
        # Đợt 8 (SRS-5.1zzzzzzz319): công tắc gỡ — ba khối luôn là công cụ; không có gì để tra thì ba khối đều rỗng, khỏi mở vòng công cụ.
        goi_y_tra = agent_ban.goi_y(self, conv, project)
        dung_agent_ban = bool(goi_y_tra)
        system += goi_y_tra
        system += khoi_tin_tra_loi(conv.tin_tra_loi)   # SRS-5.1zzzzzzz270
        # SRS-5.1zzzzzzz343 (cham hai_can_da_ban sau #260: "Em chưa đổi gì trong rổ hết" — chữ nội bộ của khối này lọt ra lời khách): không dùng chữ "rổ".
        if conv.y_luot.get("chua_ro_can"):   # SRS-5.1zzzzzzz310: dữ kiện hệ thống — chưa đổi căn nào
            dk_can = ("\nHỆ THỐNG: khách muốn sửa hoặc đổi trạng thái một căn nhưng lời khách chưa chỉ ra căn nào trong các căn khách đã gửi ("
                      + "; ".join(conv.y_luot["chua_ro_can"]) + "). CHƯA đổi gì ở căn nào")
            system += _hoi("chua_ro_can", dk_can + f". Việc lượt này (thay {NHAN_VIEC_LUOT}): hỏi lại khách căn nào và đổi gì.\n", dk_can + ".\n")
        elif len([li for li in conv.listings if not self._is_stub_listing(li)]) >= 2 and not any(
                r and r[0] == "set_status" for r in (conv.last_receipts or [])):
            # SRS-5.1zzzzzzz343 (cham hai_can_da_ban 2/2 trượt sau #260, cũng có trên nền: "à căn đó anh bán được rồi em nhé" → AI bóc tách không tạo
            # thao tác đổi trạng thái → không có cờ chua_ro_can → model viết lời tự chọn một căn và chúc mừng, dữ liệu vẫn "đang bán"). DỮ KIỆN
            # hệ thống, không đoán ý khách bằng chữ: lượt này không đổi trạng thái căn nào — model đọc nghĩa lời khách, nếu khách báo bán / cho thuê
            # / ngưng mà chưa rõ căn thì hỏi lại.
            nhan = "; ".join(li.label() for li in conv.listings if not self._is_stub_listing(li))
            system += ("\nHỆ THỐNG: khách đang có nhiều căn (" + nhan + "). Lượt này hệ thống chưa đổi trạng thái căn nào. Khách vừa báo một căn "
                       "đã bán / đã cho thuê / ngưng bán mà chưa rõ căn nào thì hỏi lại căn nào (kể tên các căn cho khách chọn).\n")
        # A seller in a project WITH an inventory → the reply runs through the agent LOOP (same
        # sales-mode prompt + tools). The model decides per turn whether to query the catalog,
        # add a resolved căn, learn a fact, or ask for a link — NO keyword gate (Mảnh B). A plain
        # listing (no project inventory) uses the single chat call, unchanged.
        # Length is model-decided from the prompt (short while chatting, full ad when complete) —
        # NOT clamped by a token cap (Vietnamese is token-dense; a tight cap hard-cuts mid-word).
        viec = self._ghi_viec(conv, lambda: TrangThaiLuot(
            pha="thu_thap" if not is_listing_post else "trinh_nhap" if trinh_nhap else "sau_nhap", next_field=None if is_listing_post else next_field,
            khoi=tuple(khoi), hoi_ve=conv.hoi_ve_luot, muon_dang=bool(conv.y_luot.get("xin_dang") or conv.y_luot.get("xin_xem_tin")), thieu_toi_thieu=bool(toi_thieu),
            da_co_nhap=any(t.role == "assistant" and "📋" in (t.content or "") for t in conv.history), trang_thai=conv.active.status or "",
            duyet=conv.duyet_luot, yeu_cau_viet=bool(conv.y_luot.get("yeu_cau_viet"))), khoi)
        bo = set(viec.bo) if viec is not None else set()   # viec_luot lỗi → giữ mọi khối như trước Đợt 4 (lượt vẫn trả lời)
        if "hoi_o" in bo and "hoi_o" in hoi:
            hoi["hoi_o"] = (hoi["hoi_o"][0], viec_theo_khoi(viec.ten, hoi["hoi_o"][0]), hoi["hoi_o"][2])
        for ten, (loi, khi_bo, hoan) in hoi.items():
            system = system.replace(f"\x00{ten}\x00", khi_bo if ten in bo else loi)
            if ten in bo and hoan is not None:
                hoan()
        xin_sao = xin_sao and "xin_sao" not in bo
        with _do(conv, "tra_loi"):
            if conv.vong_gop is not None:   # SRS-5.1zzzzzzz371: bước 2 của vòng agent gộp — cùng cuộc hội thoại công cụ với bước ghi
                reply, da_tra = agent_gop.viet(self, conv, project, system, captured, REPLY_MAX_TOKENS)
                system += da_tra
            elif dung_agent_ban:
                reply, da_tra = agent_ban.chay(self, conv, project, system, REPLY_MAX_TOKENS)
                system += da_tra   # lần soát / gọi lại của lượt viết với đúng dữ liệu model vừa tra
            elif project is not None and project.units:
                reply = self._agent_reply(conv, project, system, now)
            else:
                reply = self._provider.reply(system, conv.messages(), max_tokens=REPLY_MAX_TOKENS).strip()

        if not reply:   # SRS-5.1zzzzzzz82: không gửi "kết nối mạng gián đoạn, nhắn lại giúp em" — server giữ chỗ rồi tự thử lại
            raise LoiTraLoi("lời gửi khách rỗng")

        # SRS-5.1zzzzzzz204: lượt trình bản nháp mà model đáp như chat thường (ban-thu-ban 26/10 Âu Cơ: tám lượt không có bản tin vì
        # `listing_proposed` đã bật), hoặc bản tin thiếu câu mời nhắn Zalo (khối 4 của AD_FORMAT). AU-14 (Đợt 4, SRS-5.1zzzzzzz328): lý do này
        # đi CHUNG vòng soát hình thức — cả lượt tối đa MỘT lần gọi lại (bản trước: soát → cổng bản nháp → soát = tới 3 lần, sát trần 90 s
        # của bridge). Lần gọi lại không ra bản tin thì không đè bản tin đã có.
        goc = _bo_markdown(reply)
        ly_nhap = _ly_do_trinh_nhap(goc) if trinh_nhap else []
        if ly_nhap:
            log.warning("Lượt trình bản nháp: %s — vào vòng soát chung (một lần gọi lại)", ly_nhap[0][:40])
        reply = self._soat_hinh_thuc(conv, system, goc, them=ly_nhap,
                                     nhan=(lambda lai: _la_ban_nhap(lai) or not _la_ban_nhap(goc)) if trinh_nhap else None)
        if trinh_nhap and not _la_ban_nhap(reply):
            conv.listing_proposed = False   # bản tin vẫn không ra: lượt sau trình lại, không nói phí khi khách chưa thấy bản tin
        if trinh_nhap:
            reply = cat_truoc_mo_dau(reply, customer_pronoun, goi_toi_khach(customer_pronoun, conv.assistant.name)[1])
        if xin_sao:
            reply = self._gan_xin_sao(conv, reply)

        if "📋" in reply:
            conv.prop.fields.pop("_da_bao_dang", None)   # bản tin mới → lần duyệt kế được báo đăng / cập nhật lại (SRS-5.1zzzzzzz220)
        conv.history.append(Turn("assistant", reply, now))
        conv.last_ai_at = now
        return self._build_result(conv, reply, captured, now)

    def _tinh_hinh_tin(self, conv: Conversation) -> dict | None:
        """Số khách quan tâm / câu hỏi / lịch xem THẬT của tin đang nói (SRS-5.1zzzzzzz116). Kho không có / đọc lỗi → None (bot nói
        kiểm lại rồi báo, không đoán)."""
        doc = getattr(self._convstore, "tinh_hinh_tin", None)
        if doc is None:
            return None
        try:
            return doc(conv)
        except Exception as e:  # noqa: BLE001
            log.warning("tinh_hinh_tin lỗi: %s", e)
            return None

    def _khoi_cau_chuan(self, conv: "Conversation | None" = None) -> str:
        """Câu chuẩn người chấm sửa ở CRM làm ví dụ (SRS-5.1zzzzzzz88). Kho không có bảng / đọc lỗi → "" (prompt như cũ)."""
        doc = getattr(self._convstore, "cau_chuan_mau", None)
        if doc is None:
            return ""
        try:
            if conv is not None:
                with _do(conv, "cau_chuan"):
                    return khoi_cau_chuan(doc())
            return khoi_cau_chuan(doc())
        except Exception as e:  # noqa: BLE001 — thiếu ví dụ không được làm hỏng lượt trả lời
            log.warning("khoi_cau_chuan lỗi: %s", e)
            return ""

    def _khoi_diem_tin(self, conv: Conversation, now: float) -> str:
        """Khối ĐIỂM TIN cho model (SRS-5.1zzzzzzz216): cùng số `gamification` mà `TurnResult` trả bridge — một nguồn, không tính lại
        kiểu khác. Ô còn thiếu theo `missing_fields()`, ảnh theo `Listing.media` (ảnh khách đã gửi qua chat)."""
        timeliness = self._timeliness(conv, now)
        anh_du = self._anh_du()
        so_anh = so_anh_tinh_diem(conv.active)   # ảnh tính điểm (trừ ảnh QC chấm chắc chắn không phải căn)
        diem = g.property_score(do_du_tin(conv.active, anh_du, so_anh), timeliness)   # SRS-5.1zzzzzzz423: điểm có phần ảnh
        diem_du_anh = g.property_score(do_du_tin(conv.active, anh_du, anh_du), timeliness)   # cùng tin, đủ ảnh thì được bao nhiêu
        tat_ca = [g.property_score(do_du_tin(li, anh_du), timeliness) for li in conv.listings] or [diem]
        diem_nguoi = g.user_score(tat_ca, num_listings=len(conv.listings))
        qc = qc_anh_cua(conv.active)
        cl = chat_luong_anh(conv.active)
        return khoi_diem_tin(diem, self._hang(conv.user_key, diem_nguoi), conv.prop.missing_fields(), so_anh, conv.prop,
                             anh_du=anh_du, diem_du_anh=diem_du_anh,
                             chat_luong_anh=None if cl is None else round(cl * 100), goc_qc=str(qc.get("goc_can_xin") or ""))   # hạng: chỉ tên (SRS-349)

    def _anh_du(self) -> int:
        """Số ảnh để phần ảnh của điểm tin đạt trọn — cùng mốc với cụm xin ảnh sau đăng (SRS-420/421)."""
        return min(ANH_TIN_DEP, self._max_photos or ANH_TIN_DEP)

    def _ghep_cau_chuan(self, system: str, conv: "Conversation | None" = None) -> str:
        """Ghép khối câu chuẩn vào system TRƯỚC `RANH_GIOI_CACHE` (SRS-5.1zzzzzzz180): khối giống nhau cho mọi khách và chỉ đổi khi người
        chấm sửa (nhớ 60 giây), nên nằm trong phần được cache — lấy 16 dòng thay vì 8 mà lượt sau đọc lại gần như miễn phí. Prompt không
        có dấu (nhánh cũ) thì nối cuối như trước."""
        k = self._khoi_cau_chuan(conv)
        if not k:
            return system
        if RANH_GIOI_CACHE in system:
            return system.replace(RANH_GIOI_CACHE, k + RANH_GIOI_CACHE, 1)
        return system + k

    def _khoi_danh_gia(self, conv: Conversation) -> str:
        """Khách vừa chấm sao (đã kiểm trích dẫn) → dặn model cảm ơn / xin lỗi. Kho ghi ở server (có tên khách, chạy nền)."""
        dg = conv.y_luot.get("danh_gia")
        return khoi_cam_on_sao(dg[0]) if dg else ""

    def _nen_xin_sao(self, conv: Conversation) -> bool:
        """Mỗi khách xin chấm sao MỘT lần (SRS-5.1zzzzzzz104): kho có bảng `danh_gia_ai` mới quyết; kho khác (SQLite / thử) không xin.
        Lượt khách vừa chấm / xin gặp người thật thì không xin."""
        da_xin = getattr(self._convstore, "da_xin_danh_gia", None)
        if da_xin is None or conv.y_luot.get("danh_gia") or conv.y_luot.get("can_nguoi_that") or conv.user_key in self._da_xin_sao:
            return False
        try:
            return not da_xin(conv.user_key)
        except Exception as e:  # noqa: BLE001 — đọc kho lỗi thì thôi không xin, không làm hỏng lượt
            log.warning("da_xin_danh_gia lỗi: %s", e)
            return False

    def _gan_xin_sao(self, conv: Conversation, reply: str) -> str:
        """Nối câu xin chấm sao (code sinh, đúng câu chủ dự án duyệt) thành đoạn riêng — bộ chia gửi thành tin nhắn riêng."""
        self._da_xin_sao.add(conv.user_key)
        conv.y_luot["xin_danh_gia"] = True
        p = _detect_customer_pronoun(conv)
        goi, toi = goi_toi_khach(p, conv.assistant.name)
        cau = cau_xin_sao(goi, tre=_xung_tre(p), toi=toi)
        return f"{reply.rstrip()}\n\n{cau}"

    def _soat_hinh_thuc(self, conv: Conversation, system: str, reply: str,
                        can_mua: list[dict] | None = None, them: list[str] | None = None,
                        nhan: Callable[[str], bool] | None = None) -> str:
        """Luật HÌNH THỨC code kiểm được mà không đọc ý — lệch thì gọi lại model MỘT lần kèm lý do, không tự sửa chữ.
        Bản tin (📋) phải có giá trong tiêu đề (SRS-5.1zzzzzzz86: bắn thử 20/10, bản tin CẬP NHẬT của KB3 bỏ giá dù AD_FORMAT bắt
        buộc); không mở đầu "Dạ" (SRS-5.1zzzzzzz87). Cả nhánh bán lẫn nhánh mua. `them`: lý do code đã thấy trước (cổng bản nháp, AU-14) — đi
        cùng lần gọi lại duy nhất. `nhan`: bản viết lại chỉ được nhận khi hàm này cho qua (lượt bản nháp: không đổi bản tin thành lời chat)."""
        reply = _gan_dau_ban_tin(reply)
        ly_do: list[str] = []
        # SRS-5.1zzzzzzz298 (B2 bước 1): luật GIỌNG / LẶP (không đổi sự thật, tiền, quyền riêng) vào `mem` — chế độ gọn chỉ ghi log, không gọi
        # lại model; luật giữ sự thật / tiền / riêng tư / bản tin / luật cứng chủ dự án (một câu hỏi) vẫn vào `ly_do`; lưới "mình" gỡ 26/11/2026 (SRS-546).
        mem: list[str] = []
        # Chế độ gọn là đường duy nhất (Đợt 8, SRS-5.1zzzzzzz319): luật mềm chỉ ghi log, tối đa MỘT lần gọi lại.
        if _mo_dau_da(reply):
            reply = _bo_da_dau(reply)   # "Dạ" mở đầu: code bỏ chữ, không gọi lại model
        nc = {"system": system, "can_mua": can_mua}
        lech: list[tuple[str, str]] = []
        for ten, nhom, x in _chay_luat_soat(self, conv, reply, nc):   # SRS-5.1zzzzzzz318 (AU-06): MỘT bảng luật; 483: chạy song song
            if nhom == "mem":
                mem.append(x)
            else:
                lech.append((ten, x))
        lech = [("cong_ban_nhap", x) for x in (them or [])] + lech   # lý do code thấy trước (cổng bản nháp) — tính như lệch hình thức
        ly_do = [x for _, x in lech]
        if mem:
            log.warning("Lời bot lệch luật giọng / lặp (%d, chế độ gọn — không gọi lại): %s", len(mem), " | ".join(x[:40] for x in mem))
        if lech and all(t in ("tieu_de", "binh_luan_gia") for t, _ in lech):   # SRS-5.1zzzzzzz567: lệch nhỏ code tự gọt được thì khỏi viết lại
            gon = _bo_cau_binh_gia(reply, nc["cum_gia"]) if nc.get("cum_gia") else reply
            if gon and _tieu_de_thieu(gon, conv.prop):
                gon = _them_gia_tieu_de(gon, conv.prop)
            if gon:
                log.warning("Code tự gọt bản tin (%s) — không gọi lại model: %s", ", ".join(t for t, _ in lech), nc.get("cum_gia") or "")
                reply, ly_do = gon, []
        if ly_do:
            # Đầu mỗi lý do (không lời khách) để truy lưới nào kích — bắn thử 368 chỉ thấy "1 lý do", không biết lý do gì.
            log.warning("Lời bot lệch luật hình thức (%d lý do: %s) — gọi lại model", len(ly_do), " | ".join(x[:40] for x in ly_do))
            with _do(conv, "tra_loi_lai"):
                lai = self._provider.reply(
                    system + "\n\n=== VIẾT LẠI LƯỢT NÀY ===\n" + " ".join(ly_do) + " Viết lại TOÀN BỘ lượt trả lời.\n",
                    conv.messages(), max_tokens=REPLY_MAX_TOKENS).strip()
            if lai and (nhan is None or nhan(_bo_markdown(lai))):
                lai = _gan_dau_ban_tin(_bo_markdown(lai))
                if _mo_dau_da(lai):   # tối đa MỘT lần gọi lại (SRS-5.1zzzzzzz298); "Dạ" còn sót thì code bỏ chữ
                    lai = _bo_da_dau(lai)
                # SRS-5.1zzzzzzz352: SOÁT LẠI bản viết lại (code, không gọi lại model lần hai). Bản trước nhận bản mới không soát, nên mọi luật
                # `ly_do` chỉ giữ được bản ĐẦU — `cao_lo` lọt "4 tầng", `ka_lo_trinh_tu` lọt "72m²". Còn lệch thì giữ bản ít lệch SỰ THẬT hơn
                # (rồi tới ít lệch hình thức); hoà thì giữ bản viết lại (đã sửa đúng điều được dặn).
                lech_lai = [(ten, x) for ten, _, x in _chay_luat_soat(self, conv, lai, nc, bo_mem=True)]
                if _nang_nhe(lech_lai) <= _nang_nhe(lech):
                    reply = lai
                if lech_lai:
                    log.warning("Bản viết lại vẫn lệch (%d: %s) — giữ bản %s", len(lech_lai), " | ".join(t for t, _ in lech_lai),
                                "viết lại" if reply is lai else "đầu")
            if any(t == "hoi_dung_o" for t, _ in lech):   # SRS-5.1zzzzzzz367: vẫn hỏi ngoài bất biến → gọt câu đó, không gửi
                sai = _hoi_sai_o(self, conv, reply)
                if sai:
                    log.warning("Lời cuối vẫn hỏi ô ngoài bất biến (%s) — gọt câu hỏi đó", ", ".join(o for o, _, _ in sai))
                    reply = _bo_cau_hoi_sai(reply, [t for _, t, _ in sai])
        reply = _bo_gach_cheo(reply, self._goi_toi(conv)[0])
        if "📋" in reply:   # SRS-5.1zzzzzzz559: bản tin là chữ công khai — số nhà của căn không vào tin (lời chat trước 📋 giữ nguyên)
            truoc, tin = reply.split("📋", 1)
            reply = truoc + "📋" + bo_so_nha(tin, conv.prop.fields.get("dia_chi"), conv.prop.fields.get("duong"))
        return reply

    def _ghi_duyet_luot(self, conv: Conversation) -> None:
        """Lời duyệt / không duyệt bản nháp lượt này → DB (`chu_duyet_at` + mô tả) trên CĂN KHÁCH DUYỆT (SRS-5.1zzzzzzz47 / 89 / 544). Căn duyệt
        khác căn đang nói sau khi áp thao tác → bỏ cờ duyệt của lượt (lời lượt nói về căn đang nói)."""
        ghi_duyet = getattr(self._convstore, "ghi_duyet", None)
        # SRS-5.1zzzzzzz544 (audit ECC chat Zalo P0-2): dấu duyệt + mô tả ghi lên CĂN KHÁCH DUYỆT (chốt lúc quyết duyệt), không phải căn
        # đang nói sau khi áp thao tác — "ok đăng đi em, anh còn căn nữa…" từng đặt dấu duyệt lên căn mới.
        can_duyet = next((li for li in conv.listings if li.listing_id == conv.duyet_can_id), conv.active)
        if conv.duyet_luot and ghi_duyet is not None:
            try:
                self._convstore.save(conv)
                ghi_duyet(conv, conv.duyet_luot == "dong_y", can=can_duyet)
                # Mô tả trên web = ĐÚNG bản tin khách vừa duyệt (SRS-5.1zzzzzzz89): trước đây lõi không ghi `description` ở đâu
                # cả — tin lên web không có mô tả, CRM báo "thiếu mô tả" dù khách đã duyệt cả bài.
                ban = _ban_tin_da_trinh(conv, can_duyet)
                ghi_ban_tin = getattr(self._convstore, "ghi_ban_tin", None)
                if conv.duyet_luot == "dong_y" and ban and ghi_ban_tin is not None:
                    f = can_duyet.prop.fields
                    ghi_ban_tin(conv, bo_so_nha(ban[1], f.get("dia_chi"), f.get("duong")), can=can_duyet)
            except Exception as e:  # noqa: BLE001 — ghi duyệt hỏng thì lời bot vẫn đọc trạng thái thật
                log.warning("ghi_duyet lỗi: %s", e)
        if conv.duyet_luot and can_duyet is not conv.active:
            # Lời lượt này nói về căn ĐANG NÓI (căn mới / căn khác) — không đọc lời duyệt như duyệt căn này. Căn đã duyệt giữ `_duyet_ban`:
            # lượt quay lại căn đó báo đăng qua nhánh "đã duyệt từ trước, nay mới lên web".
            log.warning("Duyệt căn %s, lượt kết ở căn khác — lời lượt này không coi là lượt duyệt", can_duyet.ma_tin)
            conv.duyet_luot = None

    @staticmethod
    def _quyet_duyet(conv: Conversation, plan: dict, cuoi: str) -> str | None:
        """Khách duyệt bản nháp lượt này không — MỘT nơi quyết (Đợt 4, AU-10, SRS-5.1zzzzzzz328; bản trước bốn chỗ ghi đè nhau). Thứ tự:
        1. Chưa trình bản nháp, hay tin là sticker trung tính của bridge (không rõ vui / bực, bản TS laStickerTrungTinh) → không quyết.
        2. AI đọc dong_y / khong_dong_y, cụm trích có trong tin vừa nhắn (SRS-5.1zzzzzzz47).
        3. AI đọc dong_y trễ một lượt: cụm nằm trong một tin khách gửi SAU bản nháp 📋 đang chờ, bản đó CHƯA duyệt (SRS-5.1zzzzzzz247).
        4. Khách bảo đăng (`xin_dang`, SRS-5.1zzzzzzz87) = đồng ý — CHỈ khi AI không đọc khong_dong_y và bản nháp đang chờ chưa duyệt.
        5. Khách vừa dặn sửa cách viết (`yeu_cau_viet`) → chưa phải duyệt: lượt này rao lại bản sửa (SRS-5.1zzzzzzz218)."""
        if not conv.listing_proposed or la_sticker(cuoi):
            return None
        y, trich = plan.get("duyet_ban_nhap"), plan.get("duyet_trich_dan")
        moc, sau_nhap = _tin_khach_sau_ban_nhap(conv)
        cho_duyet = moc is None or conv.prop.fields.get("_duyet_ban") != moc
        kq = None
        if y in ("dong_y", "khong_dong_y") and _trich_dan_khop(trich, cuoi):
            kq = y
        elif y == "dong_y" and moc is not None and cho_duyet and any(_trich_dan_khop(trich, c) for c in sau_nhap):
            kq = "dong_y"
        # SRS-5.1zzzzzzz567: "viết tin cho chị xem" từng nằm chung xin_dang → thành duyệt đăng; xin xem không phải đồng ý.
        if kq is None and conv.y_luot.get("xin_dang") and not conv.y_luot.get("xin_xem_tin") and y != "khong_dong_y" and cho_duyet:
            kq = "dong_y"
        if kq == "dong_y" and conv.y_luot.get("yeu_cau_viet"):
            kq = "khong_dong_y"
        if kq == "khong_dong_y" and not cho_duyet:
            kq = None   # SRS-5.1zzzzzzz555 (audit chat Zalo P1-9): bản nháp đã duyệt (tin đã hiện) — khách sửa tin không hạ tin xuống
        return kq

    @staticmethod
    def _ghi_viec(conv: Conversation, dung: Callable[[], TrangThaiLuot], khoi: list[str]) -> Viec | None:
        """Việc `viec_luot` chọn cho lượt (SRS-5.1zzzzzzz314; từ Đợt 4 engine gỡ các khối hỏi trong `bo`, SRS-5.1zzzzzzz328). Ghi `_viec` và
        `_khoi` = khối CÒN LẠI (`_o_duoc_hoi` đọc lại). Lỗi (dựng trạng thái hay chọn việc) chỉ ghi log, trả None — lượt vẫn trả lời (SRS-5.1zzzzzzz315)."""
        try:
            v = viec_luot(dung())
            conv.y_luot["_khoi"] = [k for k in khoi if k not in v.bo]
            conv.y_luot["_viec"] = {"ten": v.ten, "o": v.o, "bo": list(v.bo)}
            return v
        except Exception as e:  # noqa: BLE001 — không được chặn lời gửi khách
            log.warning("viec_luot lỗi (bỏ qua, lượt vẫn trả lời): %s: %s", type(e).__name__, e)
            return None

    @staticmethod
    def _inventory_tools() -> list[dict]:
        """The tools the agent loop can call — read/query/learn the project inventory, and add
        a resolved căn to the seller's basket. Attribute keys are FREE-FORM (works for houses
        and condos alike). The model reasons over these; the engine executes + verifies each."""
        return [
            {"name": "tra_can",
             "description": "Tra những gì ĐÃ BIẾT về MỘT căn theo mã số căn (mẫu nhà, giá, diện "
                            "tích, vị trí...). Trả 'chưa có' nếu dự án không có mã căn đó.",
             "input_schema": {"type": "object",
                              "properties": {"ma_so_can": {"type": "string"}},
                              "required": ["ma_so_can"]}},
            {"name": "tim_can",
             "description": "Tìm (các) căn theo tiêu chí. `where` = lọc theo thuộc tính bất kỳ "
                            "(vd {\"mau_nha\":\"Cosmo Gen 2\"} hoặc {\"loai_can\":\"2PN\",\"view\":\"hồ\"}). "
                            "`lon_nhat`/`nho_nhat` = tên thuộc tính SỐ để lấy căn lớn/nhỏ nhất "
                            "(vd dien_tich_dat, dien_tich, tang, gia). Trả rỗng nếu chưa đủ dữ liệu "
                            "— KHÔNG đoán.",
             "input_schema": {"type": "object", "properties": {
                 "where": {"type": "object", "additionalProperties": {"type": "string"}},
                 "lon_nhat": {"type": "string"}, "nho_nhat": {"type": "string"}}, "required": []}},
            {"name": "tra_mau_nha",
             "description": "Tra thông số CHUNG của một MẪU NHÀ / loại căn (vd 'Cosmo Gen 2', "
                            "'Office 1'): số tầng, số phòng ngủ, mặt tiền, bố trí... — áp dụng cho "
                            "MỌI căn cùng mẫu. Đây là KIẾN THỨC CHUNG đã lưu (KHÔNG phải tra "
                            "internet). Trả 'chưa có' nếu dự án chưa có mẫu đó.",
             "input_schema": {"type": "object",
                              "properties": {"ten_mau": {"type": "string"}},
                              "required": ["ten_mau"]}},
            {"name": "du_lieu_du_an",
             "description": "Xem em ĐÃ BIẾT gì / CHƯA BIẾT gì về rổ hàng dự án (số căn đã có, "
                            "tổng số căn khách khai, thuộc tính nào đã có). Dùng để biết cần hỏi "
                            "khách bổ sung gì.",
             "input_schema": {"type": "object", "properties": {}, "required": []}},
            {"name": "ghi_nho_can",
             "description": "GHI NHỚ dữ kiện CÔNG CỘNG về một căn (vd căn 26 là lô góc, diện tích "
                            "92m2 — KHÔNG phải giá). Lưu vào KIẾN THỨC CHUNG của dự án, dùng lại cho "
                            "seller sau. `nguon` = nguồn ('khách', 'tài liệu', hoặc link web).",
             "input_schema": {"type": "object", "properties": {
                 "ma_so_can": {"type": "string"},
                 "thuoc_tinh": {"type": "object", "additionalProperties": {"type": "string"}},
                 "nguon": {"type": "string"}},
                 "required": ["ma_so_can", "thuoc_tinh"]}},
            {"name": "ghi_nho_du_an",
             "description": "GHI NHỚ dữ kiện CÔNG CỘNG cấp DỰ ÁN (vd 'dự án có 50 lô', quy hoạch, "
                            "tiện ích) vào kiến thức chung. Dùng cho thông tin công cộng, có NGUỒN "
                            "(khách khai / tài liệu / web). `tong_so_can` nếu biết tổng số căn.",
             "input_schema": {"type": "object", "properties": {
                 "thuoc_tinh": {"type": "object", "additionalProperties": {"type": "string"}},
                 "nguon": {"type": "string"}},
                 "required": ["thuoc_tinh"]}},
            {"name": "them_can_vao_ro",
             "description": "Thêm một căn (đã xác định RÕ mã số căn) vào RỔ HÀNG của khách đang "
                            "chat — tự lấy mẫu nhà/giá/diện tích từ bộ nhớ dự án. Chỉ gọi khi đã "
                            "chắc chắn hoặc khách đã xác nhận đúng căn.",
             "input_schema": {"type": "object",
                              "properties": {"ma_so_can": {"type": "string"}},
                              "required": ["ma_so_can"]}},
        ]

    @staticmethod
    def _goi_toi(conv: Conversation) -> tuple[str, str]:
        """(cách gọi khách, bot tự xưng) cho câu mẫu code gửi thẳng — cùng nguồn `xung_ho.goi_toi` với lượt model (SRS-5.1zzzzzzz250)."""
        return goi_toi_khach(_detect_customer_pronoun(conv), conv.assistant.name)

    def _ket_qua_phieu(self, conv: Conversation, nguon: str) -> str:
        """Lời công cụ ghi nhớ trả model: admin → đã vào kho chung; người khác → mới là một phiếu, chưa nói như sự thật (SRS-249)."""
        if self._ma_phieu(conv.user_key).startswith("chac_chan:"):
            return f"Đã lưu thẳng vào kiến thức chung dự án (admin, nguồn: {nguon})."
        return (f"Đã ghi (nguồn: {nguon}) — thông tin CHƯA CHẮC CHẮN (mới một người báo; đủ người xác nhận hoặc admin xác nhận thì "
                "thành chắc chắn). Người khác hỏi tới thì bot nói kèm \"em chưa xác minh\" (SRS-5.1zzzzzzz445).")

    def _exec_tool(self, conv: Conversation, project: Project, call) -> str:
        """Run ONE tool the model asked for, against the REAL store/basket, and return a short
        result string. The engine is the source of truth — tools return only true data (never
        a guess), so the model's reply can't fabricate."""
        name, inp = call.name, (call.input or {})
        if name == "tra_can":
            r = inv.lookup(project, str(inp.get("ma_so_can", "")))
            if not r:
                return "Dự án chưa có mã căn này."
            # Enrich with the MẪU NHÀ's shared specs (số tầng, số phòng...) so a căn lookup already
            # carries its model's details — the model can describe the căn without a second call.
            ut = project.find_unit_type(r.get("mau_nha") or r.get("unit_type"))
            if ut is not None and ut.specs:
                r = {**r, "mau_nha_chi_tiet": ut.specs}
            return json.dumps(r, ensure_ascii=False)
        if name == "tra_mau_nha":
            ut = project.find_unit_type(str(inp.get("ten_mau", "")))
            if ut is None or not ut.specs:
                return "Dự án chưa có thông số cho mẫu nhà này."
            return json.dumps({"mau_nha": ut.name, **ut.specs}, ensure_ascii=False)
        if name == "tim_can":
            where = inp.get("where") if isinstance(inp.get("where"), dict) else None
            units = inv.find(project, where=where or None,
                             largest=inp.get("lon_nhat") or None, smallest=inp.get("nho_nhat") or None)
            if not units:
                return "Không có căn nào khớp / chưa đủ dữ liệu cho tiêu chí này."
            return "; ".join(json.dumps(u.known(), ensure_ascii=False) for u in units[:12])
        if name == "du_lieu_du_an":
            return json.dumps(inv.coverage(project), ensure_ascii=False)
        if name == "ghi_nho_can":
            attrs = inp.get("thuoc_tinh") if isinstance(inp.get("thuoc_tinh"), dict) else {}
            nguon = str(inp.get("nguon") or "").strip() or conv.user_key   # chữ ghi nguồn; phiếu theo người nói (SRS-249)
            inv.remember(project, str(inp.get("ma_so_can", "")),
                         {k: str(v) for k, v in attrs.items()}, voter=self._ma_phieu(conv.user_key))
            self._projects.save(project)
            return self._ket_qua_phieu(conv, nguon)
        if name == "ghi_nho_du_an":
            attrs = inp.get("thuoc_tinh") if isinstance(inp.get("thuoc_tinh"), dict) else {}
            nguon = str(inp.get("nguon") or "").strip() or conv.user_key
            merge_facts(project.attributes, project.votes,
                        {k: str(v) for k, v in attrs.items() if str(v).strip()}, voter=self._ma_phieu(conv.user_key))
            self._projects.save(project)
            return self._ket_qua_phieu(conv, nguon)
        if name == "them_can_vao_ro":
            code = str(inp.get("ma_so_can", "")).strip()
            if not code:
                return "Thiếu mã số căn."
            u = project.find_unit(code)
            row = {"ma_so_can": code, "du_an": project.name}
            if u is not None:  # pull PUBLIC facts from the shared catalog
                for src, dst in (("mau_nha", "unit_type"), ("dien_tich", "dien_tich"),
                                 ("quy_cach_ban_giao", "quy_cach_ban_giao")):
                    if u.attrs.get(src):
                        row[dst] = u.attrs[src]
            pb = conv.price_book.get(normalize_project_name(code))  # the SELLER's own price, if any
            if pb:
                for k, v in pb.items():
                    if k.startswith("gia") and v:
                        row[k] = v
            self.import_listings(conv.user_key, [row])
            n = sum(1 for li in conv.listings if li.prop.fields.get("ma_so_can"))
            return f"Đã thêm căn {code} vào rổ. Rổ giờ có {n} căn."
        return "Không rõ công cụ."

    def _agent_reply(self, conv: Conversation, project: Project, base_system: str, now: float) -> str:
        """The DEFAULT reply for a project-inventory seller (Mảnh B): run the SAME sales-mode
        prompt (`base_system` = collect / draft-ad / fee, + basket + memory) but as a tool-using
        AGENT LOOP. The model decides per turn — reply, query the catalog, resolve 'căn góc lớn
        nhất' → a real mã số căn, ask for a link when data is missing, learn a fact, add to the
        basket — with NO keyword gate. A manual loop so the engine executes/verifies every tool."""
        system = base_system + _AGENT_TOOL_GUIDE
        messages: list[dict] = [
            {"role": m.role, "content": m.content} for m in conv.messages()
        ] or [{"role": "user", "content": conv.history[-1].content}]
        tools = self._inventory_tools()
        final = ""
        for _ in range(MAX_AGENT_STEPS):
            turn = self._provider.converse(system, messages, tools, max_tokens=REPLY_MAX_TOKENS)
            if turn.text:
                final = turn.text
            if turn.tool_calls:  # our custom tools → execute + feed results back
                messages.append({"role": "assistant", "content": turn.assistant_content})
                messages.append({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": c.id, "content": self._exec_tool(conv, project, c)}
                    for c in turn.tool_calls
                ]})
                continue
            if turn.stop_reason == "pause_turn":  # a server tool (web_search) needs another round-trip
                messages.append({"role": "assistant", "content": turn.assistant_content})
                continue
            break
        goi, toi = self._goi_toi(conv)
        return final or cau_mau.cau("hoi_ro_can", goi, toi=toi)

    @staticmethod
    def _project_map_doc(project: Project | None, voter: str | None = None) -> dict[str, str] | None:
        """The project's stored phân-lô / sơ-đồ / quy-hoạch map doc, if any (most recent) — chỉ tài liệu đã duyệt / của chính người hỏi."""
        if project is None:
            return None
        needles = ("phan lo", "so do", "ban do", "quy hoach")
        for d in reversed(project.docs_cho(voter)):
            hay = normalize_project_name((d.get("title") or "") + " " + (d.get("kind") or ""))
            if any(n in hay for n in needles):
                return d
        return None

    def _media_request_reply(self, conv: Conversation, project: Project | None, text: str) -> str:
        """Answer a 'cho xem bản vẽ/mặt bằng căn X' request WITHOUT touching the basket. Resolve
        the căn → its mẫu nhà, and point to the model's stored brochure/floor-plan if we have it
        (units of a model share it); else be honest and offer to get it."""
        # The seller is asking about the PROJECT'S phân-lô/bản-đồ and we DO hold it as a grounded
        # doc → READ it to answer (they want us to consult the map), and offer the stored file. This
        # fixes AOND wrongly insisting "em CHƯA có bản vẽ" when the phân lô .md is right there.
        if conv.y_luot.get("ban_do_du_an"):   # AI đọc: khách xin bản đồ / phân lô của cả dự án (SRS-5.1zzzzzzz55)
            doc = self._project_map_doc(project, conv.user_key)
            if doc is not None:
                answer = self._answer_from_docs(conv, project, text)
                link = doc.get("web_url")
                if link:
                    answer += f"\n\n📐 File phân lô / bản đồ: {link}"
                return answer
        codes = re.findall(r"\d+[\w\-/]*", text)
        mau = None
        if project is not None:
            for c in codes:
                u = project.find_unit(c)
                if u is not None and u.attrs.get("mau_nha"):
                    mau = u.attrs["mau_nha"]
                    break
            if mau is None:  # maybe they named the model directly ("bản vẽ mẫu Cosmo")
                for ut in project.unit_types:
                    if normalize_project_name(ut.name) in normalize_project_name(text):
                        mau = ut.name
                        break
        ut = project.find_unit_type(mau) if (project is not None and mau) else None
        who = (f"căn {codes[0]}" if codes else "căn mình")
        if mau:
            who += f" (mẫu {mau})"
        if ut is not None and ut.media:
            # SRS-5.1zzzzzzz249: ảnh bản vẽ có link công khai → bridge GỬI ẢNH (TurnResult.ban_ve); PDF thì dán link. Tệp cũ ở kho riêng
            # (không link) thì nói thật là chưa gửi được, không hứa "để em gửi lại" khi không có đường gửi.
            anh = [m["web_url"] for m in ut.media if m.get("web_url") and str(m.get("content_type", "")).startswith("image/")][:3]
            pdf = next((m["web_url"] for m in ut.media if m.get("web_url") and m.get("content_type") == "application/pdf"), "")
            goi, toi = self._goi_toi(conv)
            if anh:
                conv.y_luot["ban_ve"] = anh
                return cau_mau.cau("ban_ve_gui_kem", goi, toi=toi, mau_nha=ut.name) + (f"\nPDF: {pdf}" if pdf else "")
            if pdf:
                return cau_mau.cau("ban_ve_pdf", goi, toi=toi, mau_nha=ut.name, link=pdf)
        return self._cau_khach(conv, "chua_co_ban_ve", can=who)

    def _answer_from_docs(self, conv: Conversation, project: Project, text: str) -> str:
        """Answer a factual question STRICTLY from the project's stored source docs — a focused
        call (docs + the question only) so the model reads the document instead of following the
        collection script or recalling/fabricating. The seller's OWN price book (private, from any
        price list they sent) is injected too, so a price question is answered from it instead of
        the price-free shared catalog — otherwise AOND wrongly says 'em chưa có giá'."""
        structured = self._structured_shared_block(project)  # mẫu nhà specs + project facts
        system = (
            khoi_nhan_vat(conv.assistant.name, "khách", kem_giong=False)
            + build_project_docs_block(project.name, project.docs_cho(conv.user_key))
            + (f"\n\n=== KIẾN THỨC CHUNG DỰ ÁN (em ĐÃ CÓ SẴN) ===\n{structured}\n" if structured else "")
            + self._seller_price_block(conv)
            + "\nTrả lời câu hỏi của khách NGẮN GỌN, ĐÚNG theo tài liệu / mẫu nhà / bảng giá trên. Khi "
            "khách hỏi chi tiết MẪU NHÀ (số tầng, số phòng, bố trí), TRẢ LỜI NGAY từ mục MẪU NHÀ — đó "
            "là kiến thức chung em ĐÃ CÓ, KHÔNG nói 'em không tra cứu được'. Thân thiện. TUYỆT ĐỐI không bịa; "
            "nếu KHÔNG có trong tài liệu lẫn bảng giá thì mới nói \"em chưa có thông tin về ý này ạ\" rồi mời khách bổ sung."
            + khoi_xung_ho(_detect_customer_pronoun(conv), conv.assistant.name, _xung_ho_doan(conv))
        )
        return self._provider.reply(system, [Message("user", text)], max_tokens=REPLY_MAX_TOKENS).strip()

    def handle_link(self, user_key: str, url: str, now: float | None = None,
                    caption: str | None = None) -> TurnResult:
        """Seller pasted ONE link — auto-detect what it is (no command needed): a Google
        Sheets / CSV / Excel → import listings; a photo/PDF → read it; a folder → the media
        path. `caption` = any words the seller sent WITH the link (e.g. "tôi bán 2 căn Cosmo
        Gen 2 trong này") — used to scope a price-list import. Entry point for a pasted link."""
        now = now if now is not None else time.time()
        text: str | None = None
        data: bytes | None = None
        media_type: str | None = None
        # Link Google Drive (file HAY thư mục) là TỆP khách gửi (ảnh / PDF), không phải trang web — phải đi đường media để
        # bộ giải link đổi ra link tải thật. Tải thô link Drive chỉ nhận trang đăng nhập Drive, bị đọc nhầm thành "trang web
        # dự án" ("đang rao dự án nào?"). Sheets là ngoại lệ (đã tách ở trên). Theo bản anh Luận 4ebeb18 (SRS-5.1zzzzzzz50).
        is_drive = extract_drive_id(url) is not None
        # SRS-5.1zzzzzzz544 (audit ECC chat Zalo P1-5): nhập bảng tính (mỗi dòng một tin, ghi lại mỗi lượt) trước đây mở cho MỌI người nhắn,
        # không trần dòng, xlsx giải nén không giới hạn. Nay chỉ admin / môi giới đã duyệt; người khác nhận câu mời gửi từng căn.
        bi_chan = False
        if bulk.sheets_export_url(url) is not None:  # Google Sheets
            bi_chan = not self._duoc_nhap_bang_tinh(user_key)
            if not bi_chan:
                try:
                    text = self._spreadsheet_text(url)
                except (FetchError, ValueError):
                    text = None
        elif not is_drive:
            try:
                data, media_type = fetch_raw(url)
            except FetchError:
                data = None
            if data is not None:
                kind = bulk.sniff_kind(data, media_type, url)
                bi_chan = kind in ("xlsx", "csv") and not self._duoc_nhap_bang_tinh(user_key)
                if kind in ("xlsx", "csv") and not bi_chan:
                    try:
                        text = bulk.xlsx_to_csv(data) if kind == "xlsx" else data.decode("utf-8-sig", "replace")
                    except ValueError as e:   # bảng quá lớn / tệp nén bất thường (bulk.xlsx_to_csv)
                        log.warning("Bảng tính bị từ chối: %s", e)
                        text = None

        if bi_chan:
            conv = self.conversation(user_key)
            reply = self._cau_khach(conv, "bang_tinh_chua_mo")
            conv.history.append(Turn("user", f"[Khách gửi bảng tính qua link: {url}]", now))
            conv.history.append(Turn("assistant", reply, now))
            conv.last_ai_at = now
            log.warning("Bảng tính: người gửi chưa được nhập hàng loạt — không đọc")
            return self._build_result(conv, reply, captured=[], now=now)

        if text is not None:  # it's a spreadsheet → bulk import
            conv = self.conversation(user_key)
            n = self.import_csv(user_key, text)
            reply = self._cau_khach(conv, "nhap_bang_tinh", n=n) if n else self._cau_khach(conv, "bang_tinh_trong")
            conv.history.append(Turn("user", f"[Khách gửi bảng tính qua link: {url}]", now))
            conv.history.append(Turn("assistant", reply, now))
            conv.last_ai_at = now
            return self._build_result(conv, reply, captured=[], now=now)

        # A WEB PAGE (project website / info page) → read + summarize to a grounded .md in the
        # project's SHARED knowledge (source = the link), so it's re-readable fast later.
        if data is not None and self._looks_like_html(data, media_type):
            return self._ingest_web_link(user_key, url, data, now)

        # Not a spreadsheet / web page → photo/PDF/folder: the vision-read path.
        return self.handle_media_batch(user_key, [url], now, caption)

    def _doc_link_web(self, conv: Conversation, url: str) -> str:
        """SRS-5.1zzzzzzz460 (chủ dự án 13/11: "họ gửi link đó làm sao tổng hợp lại dc… sau người ta có thể gửi thêm link data dự án"): tải
        trang khách gửi, AI tóm TRUNG THỰC dữ kiện BĐS trong trang, trả về một dòng gắn vào tin khách. Trang dự án và cuộc chat đã biết dự án
        → lưu vào tri thức chung của dự án (`_save_project_doc`, như `_ingest_web_link`). Mở không được → dòng nói thật để bot nhờ khách chụp
        / dán nội dung. Link của chính hệ thống / Zalo → "" (đã có đường riêng)."""
        p = urlparse(url)
        host = (p.hostname or "").lower()
        rieng = (SITE_HOST.split(":")[0].lower(), "aond.vercel.app", "nhadat.cc", "zalo.me", "zadn.vn", "zdn.vn")
        if not host or any(host == h or host.endswith("." + h) for h in rieng if h):
            return ""
        chua_mo = (f"\n[Khách gửi link trang {host} — hệ thống chưa mở được trang (trang chặn máy đọc, cần đăng nhập, hoặc lỗi mạng). Dựa vào "
                   "lời khách và tiêu đề / mô tả thẻ link nếu có; cần thêm thì nhờ khách chụp màn hình hoặc dán nội dung.]")
        try:
            data, media_type = fetch_raw(url, max_bytes=3 * 1024 * 1024, timeout=12, user_agent=TRINH_DUYET)
        except FetchError as e:
            log.warning("doc link web: hụt %s (%s)", host, type(e).__name__)
            return chua_mo
        if not self._looks_like_html(data, media_type):
            return ""
        trang = self._html_to_text(data)[:15000]
        if len(trang) < 200:
            return chua_mo
        tom = ""
        for lan in (1, 2):   # thử 13/11: lượt đầu model trả chuỗi rỗng, lượt sau cùng trang thì đọc tốt — thử lại một lần
            try:
                tom = (self._provider.chat(KHOI_DOC_LINK_WEB, [Message("user", f"Link: {url}\n\n{trang}")], max_tokens=900) or "").strip()
            except Exception as e:  # noqa: BLE001 — model hụt thì lượt vẫn chạy, chỉ là chưa đọc được trang
                log.warning("doc link web: model hụt lần %d (%s)", lan, type(e).__name__)
            if tom:
                break
            log.warning("doc link web: %s — model trả rỗng lần %d", host, lan)
        if not tom:
            return chua_mo
        log.warning("doc link web: đã đọc %s (%d ký tự trang → %d ký tự tóm)", host, len(trang), len(tom))
        loai = re.match(r"\s*LOẠI:\s*(\w+)", tom)
        du_an = conv.prop.fields.get("du_an")
        if loai and loai.group(1).lower() == "du_an" and du_an:
            try:
                self._save_project_doc(du_an, kind="tham khảo web", title=f"tham khảo web — {host}",
                                       markdown=f"# Tham khảo web — {du_an}\n\n*(Nguồn: {url})*\n\n{tom}", nguoi_gui=conv.user_key)
            except Exception as e:  # noqa: BLE001
                log.warning("doc link web: lưu tri thức dự án hụt (%s)", type(e).__name__)
        return f"\n[Khách gửi link trang {host} — nội dung trang hệ thống đã đọc (tóm tắt trung thực):\n{tom}]"

    @staticmethod
    def _looks_like_html(data: bytes, media_type: str | None) -> bool:
        if (media_type or "").lower().startswith(("text/html", "application/xhtml")):
            return True
        head = data[:512].lstrip().lower()
        return (head.startswith((b"<!doctype html", b"<html"))
                or b"<head" in head or b"<body" in head)

    @staticmethod
    def _html_to_text(data: bytes) -> str:
        """Crude HTML → visible text (drop scripts/styles/tags, unescape entities). Good enough
        for the model to summarize — no parser dependency."""
        s = data.decode("utf-8", "replace")
        s = re.sub(r"(?is)<(script|style|noscript|template)[^>]*>.*?</\1>", " ", s)
        s = re.sub(r"(?s)<!--.*?-->", " ", s)
        s = re.sub(r"(?s)<[^>]+>", " ", s)
        return re.sub(r"\s+", " ", _html.unescape(s)).strip()

    def _ingest_web_link(self, user_key: str, url: str, data: bytes, now: float) -> TurnResult:
        """Seller gave a LINK to a project web page → read it, summarize FAITHFULLY to a grounded
        .md, and (if we know the project) store it in the SHARED project knowledge tagged with the
        source URL — so this seller and the next can ask about it. Public info, sourced — no
        fabrication. This completes the "ask for a trusted link" loop."""
        conv = self.conversation(user_key)
        du_an = conv.prop.fields.get("du_an")
        host = urlparse(url).netloc or "trang web"
        page = self._html_to_text(data)[:20000]
        conv.history.append(Turn("user", f"[Khách gửi link trang web: {url}]", now))
        if not page:
            reply = self._cau_khach(conv, "link_web_trong")
        else:
            system = (
                "Bạn là trợ lý BĐS của AI Ơi Nhà Đất. Đọc NỘI DUNG TRANG WEB dưới đây và tóm tắt "
                "TRUNG THỰC thành Markdown các thông tin CÔNG CỘNG của dự án BĐS có trong trang: "
                "chủ đầu tư, quy hoạch/tổng số căn-lô, vị trí, tiện ích, pháp lý, tiến độ, mẫu nhà... "
                "CHỈ ghi thông tin CÓ THẬT trong trang — TUYỆT ĐỐI không bịa, không thêm giá bán của "
                "người rao. Ngắn gọn, gạch đầu dòng. Nếu trang KHÔNG phải về dự án BĐS thì nói rõ."
            )
            summary = self._provider.chat(system, [Message("user", page)],
                                          max_tokens=REPLY_MAX_TOKENS).strip()
            if du_an:
                markdown = f"# Tham khảo web — {du_an}\n\n*(Nguồn: {url})*\n\n{summary}"
                self._save_project_doc(du_an, kind="tham khảo web",
                                       title=f"tham khảo web — {host}", markdown=markdown, nguoi_gui=user_key)
                goi, toi = self._goi_toi(conv)
                reply = cau_mau.cau("web_da_luu", goi, toi=toi, host=host, tom_tat=summary, url=url)
            else:
                goi, toi = self._goi_toi(conv)
                reply = cau_mau.cau("web_hoi_du_an", goi, toi=toi, host=host, tom_tat=summary)
        conv.history.append(Turn("assistant", reply, now))
        conv.last_ai_at = now
        return self._build_result(conv, reply, captured=[], now=now)

    def _escalate_oversize(self, conv: Conversation, urls: list[str], now: float) -> TurnResult:
        """The send exceeded MAX_SEND_BYTES — don't process it, hand it to a human admin (đường "khách cần người thật", xem dưới) and
        tell the seller not to worry: an admin will open this chat and handle their file/link."""
        log.warning("Oversize media send (>%d bytes) escalated to admin for %s: %s",
                    MAX_SEND_BYTES, conv.user_key, urls)
        reply = self._cau_khach(conv, "file_qua_lon")
        conv.history.append(Turn("user", f"[Khách gửi file/link >20MB: {', '.join(urls)}]", now))
        conv.history.append(Turn("assistant", reply, now))
        conv.last_ai_at = now
        # SRS-5.1zzzzzzz216 (chủ dự án 27/10: "5 làm đi"): câu mẫu `file_qua_lon` nói "Em đã báo admin rồi" nhưng danh sách
        # `admin_escalations` cũ chỉ nằm trong bộ nhớ, không ai đọc (gỡ ở SRS-490). Nay đi cùng đường "khách cần người thật" (server → `bao_can_nguoi` → tin 🙋 cho admin qua
        # escalation-feed) — một chủ cho mọi tin "nhờ admin vào chat".
        conv.y_luot = {"can_nguoi_that": f"gửi file quá {MAX_SEND_BYTES // (1024 * 1024)} MB, nhờ admin vào chat đọc giúp: "
                                         + ", ".join(urls)[:160]}
        return self._build_result(conv, reply, captured=[], now=now)

    def handle_media_batch(
        self, user_key: str, urls: list[str], now: float | None = None,
        caption: str | None = None,
    ) -> TurnResult:
        """Seller sent one or more photo/PDF links: fetch (whole send capped at MAX_SEND_BYTES),
        have the vision model read them in one call, capture any data, and reply by stating what
        we saw and asking to confirm. `caption` = words sent WITH the files (scopes a price
        list — e.g. only the 2 căn the seller rao, not the whole project inventory)."""
        now = now if now is not None else time.time()
        conv = self.conversation(user_key)
        _ANH_HUT_LUOT.set(0)   # SRS-5.1zzzzzzz541: bộ đếm tệp lưu hụt là của lượt này

        # Expand each link first: a Drive folder becomes its many child files (with the
        # API's clean names); a plain file or non-Drive link stays as one source.
        sources: list[tuple[str, str | None]] = []
        for url in urls:
            try:
                sources.extend(self._resolve(url))
            except Exception:
                sources.append((url, None))

        fetched: list[FetchedMedia] = []
        total = 0
        for src_url, name in sources:
            try:
                media = self._fetcher(src_url)
            except FetchError:
                continue
            if name:  # prefer the resolver's clean name over the download header's
                media = replace(media, filename=name)
            total += len(media.data)
            # The WHOLE send (all files/links/folders together) is capped at MAX_SEND_BYTES.
            # Over it, we don't process anything — we hand the chat to a human admin.
            if total > MAX_SEND_BYTES:
                return self._escalate_oversize(conv, urls, now)
            fetched.append(media)

        if not fetched:
            # Folder links get a specific nudge; everything else gets the friendly fallback.
            if any(is_drive_folder(u) for u in urls):
                reply = self._cau_khach(conv, "link_thu_muc_drive")
            else:
                reply = self._cau_khach(conv, "link_khong_mo_duoc")
            conv.history.append(Turn("user", f"[Khách gửi link không đọc được: {', '.join(urls)}]", now))
            conv.history.append(Turn("assistant", reply, now))
            conv.last_ai_at = now
            return self._build_result(conv, reply, captured=[], now=now)

        # Show real filenames individually; collapse unnamed files into "N ảnh / N tài liệu"
        # (Drive often stores mojibake names we drop) so the list stays readable.
        named = [m.filename for m in fetched if _ten_tep_that(m.filename)]
        n_img = sum(1 for m in fetched if not _ten_tep_that(m.filename) and m.kind == "image")
        n_pdf = sum(1 for m in fetched if not _ten_tep_that(m.filename) and m.kind == "pdf")
        parts = list(named)
        if n_img:
            parts.append(f"{n_img} ảnh")
        if n_pdf:
            parts.append(f"{n_pdf} tài liệu")
        names = ", ".join(parts)

        # A PRICE LIST / rổ hàng (many căn × giá) usually comes as a PDF, or a SINGLE image
        # screenshot of a table — try importing it as structured inventory first; if it isn't
        # one, fall through to the normal read. (A single house photo costs one extra cheap
        # extract_media call that returns la_bang_gia=false; a multi-photo batch is skipped so
        # normal photo sends aren't taxed.)
        try_inventory = any(m.kind == "pdf" for m in fetched) or (
            len(fetched) == 1 and fetched[0].kind == "image"
        )
        if try_inventory:
            result = self.import_price_list(user_key, fetched, caption=caption)
            if result is not None:
                n_new, n_imported, du_an, n_in_list, uncertain = result
                where = f" — dự án {du_an}" if du_an else ""
                # GỬI FILE ≠ RAO: nothing entered the rổ (no explicit rao intent) → keep the price
                # list as reference and ASK which căn they want to rao. Don't auto-list.
                if n_imported == 0:
                    cap_line = f"“{caption.strip()}” — " if caption and caption.strip() else ""
                    reply = cap_line + _xung_ho_cau(   # SRS-5.1zzzzzzz546: giọng theo giong.GIONG (không in đậm, chữ HOA, "rổ", emoji)
                        f"Em đọc được bảng giá ({names}) rồi, có {n_in_list} căn{where}; giá từng căn em lưu lại để tra, chưa đưa căn nào "
                        "lên tin. Anh/chị muốn rao căn nào, hay hỏi giá căn nào cũng được?", *self._goi_toi(conv))
                    reply = self._hoi_trung_ten(conv, reply)
                    conv.history.append(Turn("user",
                        f"[Khách gửi bảng giá tham chiếu: {names}]" if not caption else
                        f"[Khách nhắn: “{caption.strip()}” kèm bảng giá: {names}]", now))
                    conv.history.append(Turn("assistant", reply, now))
                    conv.last_ai_at = now
                    return self._build_result(conv, reply, captured=[], now=now)
                # If the seller scoped it ("chỉ 2 căn Cosmo Gen 2"), say we took only those.
                scope = (f" (bảng có {n_in_list} căn, em chỉ lấy đúng {n_imported} căn anh/chị rao)"
                         if n_imported < n_in_list else "")
                if n_new == n_imported:
                    body = f"nhập {n_imported} căn vào danh sách tin{where}{scope} rồi, mỗi căn ghi theo mã lô, mẫu nhà và giá."
                elif n_new == 0:
                    body = f"thấy {n_imported} căn này đã có trong danh sách tin{where}{scope}, em sửa lại giá và thông tin, không thêm trùng."
                else:
                    body = f"thêm {n_new} căn mới, sửa lại {n_imported - n_new} căn đã có{where}{scope}, không thêm trùng."
                cap_line = f"“{caption.strip()}” — " if caption and caption.strip() else ""
                # Ambiguous scope → import the best guess but ASK to confirm (don't guess silently).
                if uncertain:
                    picked = ", ".join(f"lô {li.prop.fields['ma_so_can']}"
                                       for li in conv.listings if li.prop.fields.get("ma_so_can"))
                    tail = f"\nEm chưa chắc ý anh/chị nên tạm lấy {picked}. Đúng mấy căn này không, hay anh/chị muốn căn khác?"
                else:
                    tail = "\nAnh/chị xem giúp em có đúng không, cần sửa căn nào thì báo em."
                reply = cap_line + _xung_ho_cau(f"Em đọc bảng giá ({names}) và {body}{tail}", *self._goi_toi(conv))
                reply = self._hoi_trung_ten(conv, reply)
                seller_said = f"[Khách nhắn: “{caption.strip()}” kèm bảng giá: {names}]" if caption and caption.strip() else f"[Khách gửi bảng giá: {names}]"
                conv.history.append(Turn("user", seller_said, now))
                conv.history.append(Turn("assistant", reply, now))
                conv.last_ai_at = now
                return self._build_result(conv, reply, captured=["ma_so_can", "gia"], now=now)

        if len(fetched) > 1:
            # A batch (folder / several links) may hold MULTIPLE different căn, or ảnh
            # shared by the whole project — figure out which before extracting anything.
            reply, captured = self._group_media_batch(conv, fetched, urls, user_key, now)
        else:
            # Inspect with Vision if this is a Real Estate Deed (Sổ đỏ / Sổ hồng / GCN QSDĐ)
            deed_data = self._provider.extract_media(
                [(m.data, m.media_type) for m in fetched],
                f"{DEED_VISION_INSTRUCTION}\n\nTệp: {names}",
                deed_extraction_schema(),
            )
            # SRS-5.1zzzzzzz255: sticker Zalo tới dưới dạng ảnh (.png) → đi đường CHỮ như sticker thường (sticker chào = "hello"), không đọc
            # như ảnh nhà, không lưu vào tin. AI quyết theo nghĩa (ô `sticker`), code chỉ nối chữ qua `sticker.ra_van_ban`.
            y_sticker = str(deed_data.get("sticker") or "").strip()
            if fetched[0].kind == "image" and y_sticker in STICKER_Y_NGHIA and not deed_data.get("la_giay_to_bds"):
                chu = ra_van_ban_sticker({"y_nghia": y_sticker, "mo_ta": str(deed_data.get("sticker_mo_ta") or y_sticker)})
                log.warning("Ảnh là sticker (%s) — đi đường chữ", y_sticker)
                return self.handle(user_key, f"{caption.strip()}\n{chu}" if caption and caption.strip() else chu, now)
            if deed_data.get("la_giay_to_bds"):
                update_fields: dict[str, str] = {}
                # SRS-5.1zzzzzzz426: ảnh sổ là bằng chứng trực tiếp → trạng thái giấy tờ (trước khi ghi ô, để câu mơ hồ cũ không chặn ô từ sổ);
                # cờ `_da_doc_so` để câu xin ảnh sổ sau đăng (2.2) không hỏi lại. Sổ không ghi nhà mà tin là nhà → hỏi hoàn công (2.3),
                # và KHÔNG đổi loại hình theo sổ (sổ chỉ có đất không biến nhà phố thành đất).
                f_so = conv.active.prop.fields
                loai_gt = deed_data.get("loai_giay_to")
                ghi_trang_thai_so(f_so, loai_gt)
                so_thieu_nha = (loai_gt in ("so_hong", "so_do") and deed_data.get("nha_tren_so") == "khong"
                                and conv.active.prop.loai_hinh in (HOUSE_TYPES | {"toa_nha", "chdv", "khach_san"}))
                if so_thieu_nha:
                    f_so["_so_chua_co_nha"] = "1"
                if deed_data.get("loai_hinh") and deed_data["loai_hinh"] != "chua_ro" and not so_thieu_nha:
                    update_fields["loai_hinh"] = deed_data["loai_hinh"]
                for f_name in (
                    "dia_chi", "dien_tich_dat", "dien_tich_nha", "dien_tich",
                    "tho_cu", "kich_thuoc", "so_thua", "so_to", "phap_ly",
                    "ten_du_an", "ma_can"
                ):
                    val = deed_data.get(f_name)
                    if val and str(val).strip():
                        update_fields[f_name] = str(val).strip()
                if "ten_du_an" in update_fields and not conv.active.prop.fields.get("du_an"):
                    update_fields["du_an"] = update_fields["ten_du_an"]
                if "ma_can" in update_fields and not conv.active.prop.fields.get("ma_so_can"):
                    update_fields["ma_so_can"] = update_fields["ma_can"]

                captured = conv.active.prop.update(update_fields)
                refs, capped = self._upload_media(   # sổ đỏ / giấy tờ: kho RIÊNG, không bao giờ lên web (§5)
                    self._folder_for(conv.active), fetched,
                    image_slots=self._max_photos - _image_count(conv.active.media), rieng=True,
                )
                conv.active.media += refs
                self._sync_media_folder(conv.active)
                if self._convstore is not None:
                    self._convstore.save(conv)

                next_field = self._o_hoi_ke(conv, conv.active.prop.missing_fields())

                details = []
                f_map = conv.active.prop.fields
                if f_map.get("dia_chi"):
                    details.append(f"• Địa chỉ: {f_map['dia_chi']}")
                dt = f_map.get("dien_tich_dat") or f_map.get("dien_tich")
                kt = f_map.get("kich_thuoc")
                kt_str = f" ({kt})" if kt else ""
                if dt:
                    details.append(f"• Diện tích: {dt}{kt_str}")
                if f_map.get("tho_cu"):
                    details.append(f"• Thổ cư công nhận: {f_map['tho_cu']}")
                st, sb = f_map.get("so_thua"), f_map.get("so_to")
                if st and sb:
                    details.append(f"• Số thửa / Tờ bản đồ: Thửa {st}, Tờ {sb}")
                if f_map.get("phap_ly"):
                    details.append(f"• Pháp lý: {f_map['phap_ly']}")

                detail_lines = "\n".join(details)
                seller_turn = f"[Khách gửi ảnh giấy tờ BĐS: {names}]" + (f" kèm tin nhắn: “{caption.strip()}”" if caption and caption.strip() else "")
                # SRS-5.1zzzzzzz82: câu sau danh sách đọc từ sổ do model viết (cùng khung hỏi theo cụm + xưng hô), không viết cứng —
                # bản cũ ghép NATURAL_QUESTIONS (lời dặn cho model) vào lời gửi khách, luôn khen "pháp lý sổ chuẩn chỉnh", gọi "anh".
                # SRS-5.1zzzzzzz318 (AU-11): lượt ảnh sổ đi qua PHIẾU LƯỢT với việc riêng (bản build_chat_system cũ đã xoá). Giữ: không khen sổ / pháp lý.
                hoi_y = (f'hỏi đúng MỘT ý: "{nhan_o(next_field, conv.active.prop)}" (khách thấy dòng nào sai sẽ tự nói)' if next_field
                         else "hỏi các dòng trên đã đúng chưa")
                if so_thieu_nha and not f_so.get("_hoan_cong"):   # SRS-5.1zzzzzzz426 (2.3)
                    hoi_y = ("hỏi đúng MỘT ý, nhẹ nhàng: trang sổ em xem chưa thấy ghi phần nhà trên đất — nhà mình đã hoàn công (cập nhật nhà "
                             "vào sổ) chưa ạ. Không nói sổ thiếu, sai hay có vấn đề")
                viec_anh = ("khách vừa gửi ảnh sổ / giấy tờ. Hệ thống đã đọc ảnh và GỬI KHÁCH các dòng sau, ngay trước lời em:\n"
                            f"{detail_lines or '(chưa đọc được dòng nào)'}\nViết 1–2 câu tiếp theo với MỘT câu hỏi cả lượt: {hoi_y}. Lượt này KHÔNG khen "
                            "sổ / pháp lý (kể cả theo khối GIỌNG), KHÔNG nói sổ \"chuẩn\", \"đầy đủ\" — em mới đọc ảnh, chưa kiểm sổ. Không lặp lại các dòng trên.")
                he = (lean_system_prompt_cho_luot(conv.assistant.name, conv.active.prop, next_field, viec=viec_anh)
                      + khoi_xung_ho(_detect_customer_pronoun(conv), conv.assistant.name, _xung_ho_doan(conv)))
                ask_tail = self._provider.reply(he, conv.messages() + [Message("user", seller_turn)],
                                                max_tokens=REPLY_MAX_TOKENS).strip()
                if not ask_tail:
                    raise LoiTraLoi("lời sau ảnh sổ rỗng")

                reply = f"📄 Thông tin đọc từ giấy tờ:\n{detail_lines}\n\n{_bo_markdown(ask_tail)}" + self._cap_note(capped, conv)
                conv.history.append(Turn("user", seller_turn, now))
                conv.history.append(Turn("assistant", reply, now))
                conv.last_ai_at = now
                return self._build_result(conv, reply, captured=captured, now=now)

            active_prop = conv.active.prop if conv.active else None
            missing = active_prop.missing_fields() if active_prop else []
            next_f = missing[0] if missing else None
            instruction = build_media_read_instruction(
                conv.assistant.name,
                pending_question=self._pending_seller_question(conv),
                prop=active_prop,
                next_field=next_f,
                cau_em_vua_nhan=self._cau_em_vua_nhan(conv),   # SRS-5.1zzzzzzz423
            ) + khoi_xung_ho(_detect_customer_pronoun(conv), conv.assistant.name, _xung_ho_doan(conv))   # SRS-5.1zzzzzzz253
            description = self._provider.describe_media(
                [(m.data, m.media_type) for m in fetched], instruction
            ).strip()
            # SRS-5.1zzzzzzz530: ảnh chụp lẻ dùng dấu DAU_TA_ANH_CHUP như đường nhiều ảnh (4790) — lời AI tả ảnh không phải lời khách, không làm
            # bằng chứng ô tin (SRS-73). Bản trước mở bằng "[Khách gửi" nên mô tả của model được tính là khách nói.
            dau = DAU_TA_ANH_CHUP if fetched[0].kind == "image" else "[Khách gửi"
            conv.history.append(Turn(
                "user",
                f"{dau} {len(fetched)} tệp ({names}). Nội dung em đọc được từ tài liệu của khách:]\n{description}",
                now,
            ))
            # OPEN-53 (SRS-5.1zzzzzzz241): AI chấm ảnh không phải ảnh thật của căn → không lưu vào tin (không tính điểm, không lên web).
            khong_phai_can = deed_data.get("khong_phai_anh_can") is True and fetched[0].kind == "image"
            if khong_phai_can:
                log.warning("Ảnh không phải ảnh căn: không lưu (%s)", names)
            # Register the project + model, then store the files where they belong: a MẪU NHÀ
            # brochure → the UnitType's shared media (units inherit), else the active căn.
            captured, capped = self._route_readout_media(conv, description, fetched, user_key, store=not khong_phai_can)
            reply = description + self._cap_note(capped, conv)   # SRS-5.1zzzzzzz254: bỏ dòng "📎 Em đã nhận…" (xưng cứng)
            if khong_phai_can:
                reply += _xung_ho_cau("\n\n(Ảnh này em chưa đưa vào tin vì trông không phải ảnh chụp thật của căn — anh/chị gửi giúp em ảnh "
                                      "tự chụp căn nhà nhé, tin có ảnh thật khách xem tin tưởng hơn.)", *self._goi_toi(conv))
            reply = self._hoi_trung_ten(conv, reply)  # read doc named a near-miss project → ASK

        if len(fetched) < len(sources):
            reply += _xung_ho_cau(f"\n\n(Có {len(sources) - len(fetched)} tệp em chưa mở được — anh/chị gửi lại giúp em nhé ạ.)",
                                  *self._goi_toi(conv))
        cau = (caption or "").strip()
        if cau and any(m.kind == "image" for m in fetched):
            # SRS-5.1zzzzzzz530 (audit luồng rao bán 20/11): người rao nhắn MỘT CÂU KÈM ẢNH ("bán nhà 4x16 Q5 12 tỷ" + ảnh) — đường ảnh chụp căn
            # chỉ đọc ảnh, câu khách gõ bị bỏ (chỉ bảng giá / giấy tờ / sticker dùng `caption`), bot hỏi lại loại nhà / vị trí / giá. Ảnh đã lưu vào
            # căn và lời tả ảnh đã vào lịch sử (dấu ảnh chụp, không làm bằng chứng); câu khách đi đường chữ như khách gõ — bóc ô, soạn tin, hỏi tiếp.
            log.warning("Ảnh kèm câu khách — câu đi đường chữ")
            return self.handle(user_key, cau, now)
        conv.history.append(Turn("assistant", reply, now))
        conv.last_ai_at = now
        return self._build_result(conv, reply, captured, now)

    def _cau_khach(self, conv: Conversation, khoa: str, **bien) -> str:
        """Câu mẫu gửi THẲNG khách, đổi "anh/chị" + "em" theo cách khách xưng (SRS-5.1zzzzzzz254, chủ dự án 28/10: câu viết cứng "anh/chị",
        "Em" sai khi khách xưng em). Chỉ cho câu mà "anh/chị" là cách gọi KHÁCH (không dùng cho câu nói về "anh/chị phụ trách")."""
        return _xung_ho_cau(cau_mau.cau(khoa, **bien), *self._goi_toi(conv))

    def cum_sau_ke(self, li: "Listing", da_hoi: set[str]) -> tuple[tuple[str, list[str]] | None, dict | None]:
        """Cụm hỏi kế sau đăng của căn `li` + kết quả tra căn gần khi cụm là so sánh (SRS-5.1zzzzzzz428). Dùng chung cho lượt chat và vòng
        nền hỏi sau đăng (SRS-5.1zzzzzzz432). Cụm so sánh chưa đủ căn → sang cụm kế, mỗi ngày tra lại một lần (`_ss_tra`)."""
        so_anh = _image_count(li.media or [])
        anh_du = min(ANH_TIN_DEP, self._max_photos)
        cum = li.prop.cum_sau_dang(da_hoi, so_anh=so_anh, anh_du=anh_du)
        kq_ss = None
        if cum and cum[0] == "so_sanh":
            hom_nay = time.strftime("%Y-%m-%d")
            if li.prop.fields.get("_ss_tra") != hom_nay:
                kq_ss = so_sanh.can_gan(self._convstore, li.listing_id)
                if not so_sanh.du_de_gui(kq_ss):
                    # SRS-5.1zzzzzzz441: chỉ hẹn mai khi tin ĐÃ có toạ độ (`cua_chu`) mà kho chưa đủ căn gần. Tin mới đăng chưa có toạ độ
                    # (cron `geocode-tick` 10 phút / lần) → lượt sau tra lại; bắn thử 12/11 bản trước khoá cả ngày nên bỏ qua cụm so sánh.
                    if kq_ss.get("cua_chu"):
                        li.prop.fields["_ss_tra"] = hom_nay
                    kq_ss = None
            if kq_ss is None:
                cum = li.prop.cum_sau_dang(da_hoi | {"sau:so_sanh"}, so_anh=so_anh, anh_du=anh_du)
        return cum, kq_ss

    def khoi_cum_sau(self, li: "Listing", cum: tuple[str, list[str]], kq_ss: dict | None) -> tuple[str, str]:
        """(khối dặn model, mốc ghi vào `_sau_da_hoi`) cho cụm sau đăng — cụm ảnh ghi theo mã cụm, cụm khác theo ô đầu."""
        xin_anh = cum[0] in CUM_XIN_ANH
        moc = f"sau:{cum[0] if xin_anh else cum[1][0]}"
        if xin_anh:
            return khoi_xin_them_anh(_image_count(li.media or []), cum[0] == "anh_lan_2", li.prop), moc
        if kq_ss is not None:
            return so_sanh.khoi_gui_so_sanh(kq_ss), moc
        ti = self._tien_ich_that(li) if cum[1][:1] == ["phu_hop_kinh_doanh"] else None   # SRS-5.1zzzzzzz427
        return khoi_hoi_sau_dang(cum[1][:1], li.prop, ti), moc

    def _tien_ich_that(self, li: "Listing | None") -> list:
        """Tiện ích thật quanh tin (`listings.tien_ich_gan`, tên + mét — SRS-5.1zzzzzzz427). Hụt / chưa geocode → [] (khối hỏi bỏ dòng dữ kiện)."""
        kho = self._convstore
        if li is None or not getattr(kho, "is_configured", False) or not getattr(li, "listing_id", None):
            return []
        try:
            r = kho._get(f"listings?id=eq.{li.listing_id}&select=tien_ich_gan")
        except Exception as e:  # noqa: BLE001
            log.warning("Tiện ích thật: tra hụt (%s)", type(e).__name__)
            return []
        return (r[0].get("tien_ich_gan") or []) if r and isinstance(r[0], dict) else []

    @staticmethod
    def _cau_em_vua_nhan(conv: Conversation) -> str:
        """Tin cuối của bot (tin nhắc / xin ảnh / câu hỏi) — cho lần đọc ảnh biết em vừa xin gì (SRS-5.1zzzzzzz423)."""
        for t in reversed(conv.history):
            if t.role == "assistant":
                return (t.content or "").strip()
        return ""

    @staticmethod
    def _pending_seller_question(conv: Conversation) -> str:
        """The seller's most recent REAL message (not a bracketed media/system marker) — passed
        into a media read so that a file re-sent right after a question gets ANSWERED from the file
        instead of a generic prompt (the seller who re-sends the phân lô wants the đường-nội-bộ
        number they just asked for). Empty if the last seller turn was itself a file/marker."""
        for t in reversed(conv.history):
            if t.role != "user":
                continue
            c = (t.content or "").strip()
            # SRS-5.1zzzzzzz218 (chat anh Luận 26/10: khách gõ "Icon" rồi gửi ảnh nhà → bot "Em chưa thấy thông tin "Icon" trong ảnh"):
            # một chữ rời không có dấu hỏi không phải câu hỏi để trả lời từ ảnh.
            if "?" not in c and len(c.split()) < 3:
                return ""
            return "" if c.startswith("[") else c
        return ""

    def _folder_for(self, listing: Listing) -> str:
        # Kho Supabase: thư mục ảnh căn = UUID tin (ràng buộc listing_media trên DB), không đổi theo địa chỉ (SRS-5.1zzzzzzz56).
        thu_muc_can = getattr(self._media_store, "thu_muc_can", None)
        if thu_muc_can is not None and la_uuid(listing.listing_id):
            return thu_muc_can(listing.listing_id)
        return listing_folder(self._canonical_du_an(listing.prop.fields.get("du_an")),
                               listing.prop.fields.get("dia_chi"),
                               listing.listing_id, listing.prop.fields.get("ma_so_can"))

    @staticmethod
    def _unittype_folder(project_name: str, ut_name: str) -> str:
        """Shared media folder for a house model: `du-an/<Dự án>/<Mẫu nhà>` — every unit of the model inherits these (brochure /
        floor-plan / renders). Tiền tố `du-an/` = kho tệp để CÔNG KHAI (ảnh, PDF) để bot gửi được cho khách (SRS-5.1zzzzzzz249)."""
        return f"du-an/{project_name}/{ut_name}"

    def _store_unittype_media(self, project_name: str, ut_name: str, items: list[FetchedMedia]) -> list[dict[str, str]]:
        """Upload model brochure/render files to the UnitType's shared folder and attach the
        refs to the UnitType (NOT to any one căn) so every unit of the model shares them."""
        project = self._projects.get(project_name)
        if project is None:
            return []
        ut = project.find_unit_type(ut_name)
        if ut is None:
            return []
        refs, _ = self._upload_media(self._unittype_folder(project.name, ut.name), items)
        ut.media += refs
        self._projects.save(project)
        return refs

    def _ingest_group_docs(
        self, project_name: str | None, items: list[FetchedMedia], kind: str,
        default_title: str | None = None, nguoi_gui: str = "",
    ) -> list[str]:
        """A seller-sent DOCUMENT (PDF brochure / phân lô / gói nội thất) → transcribe ONCE to
        a faithful grounded .md on the project, so the bot can answer factual questions about it
        later (Phase 2 grounding). Only PDFs become docs (photos are stored as media); returns
        the titles ingested (for the receipt). Best-effort — a failed transcription is skipped."""
        if not project_name:
            return []
        titles: list[str] = []
        for m in items:
            if m.kind != "pdf":
                continue
            title = default_title or (m.filename.rsplit(".", 1)[0] if m.filename else kind)
            try:
                self._ingest_doc_bytes(m.data, m.media_type, project_name, kind=kind, title=title, nguoi_gui=nguoi_gui)
                titles.append(title)
            except (FetchError, KhoTepError, ValueError):
                continue
        return titles

    def _la_tai_lieu_chung(self, description: str) -> bool:
        """Bản đọc ảnh là tài liệu CHUNG của dự án (phân lô, sơ đồ, quy cách…) hay ảnh một căn — AI đọc theo nghĩa, thay bộ dò
        từ khoá (SRS-5.1zzzzzzz55). Chỉ gọi khi có ảnh + đã biết dự án. Lỗi → coi là ảnh của căn (giữ ở căn, không mất)."""
        if not (description or "").strip():
            return False
        try:
            r = self._provider.extract(TAI_LIEU_CHUNG_SYSTEM, [Message("user", description[:6000])], tai_lieu_chung_schema())
        except Exception:  # noqa: BLE001
            return False
        return r.get("tai_lieu_chung") is True

    def _route_readout_media(
        self, conv: Conversation, description: str, fetched: list[FetchedMedia],
        user_key: str, store: bool = True, rieng: bool = False,
    ) -> tuple[list[str], int]:
        """After a vision read-out, register the project + model, then store the files where
        they BELONG: a MẪU NHÀ brochure (house model) → the UnitType's shared media (every
        unit of the model inherits them), otherwise the active căn's own folder. `store=False`
        for a pure DATA page (infometric — bảng giá/thông số): the DATA is still extracted, the
        image is abandoned. `rieng=True` (giấy tờ / không chắc là ảnh chụp thật, SRS-5.1zzzzzzz544): chỉ cất vào kho RIÊNG của căn —
        không vào kho mẫu nhà / tài liệu dự án dùng chung (cả hai công khai hoặc ai cùng dự án cũng đọc được). Returns `(captured, n_capped)`."""
        proj = self.register_project_from_text(description, voter=user_key)
        ut = self.register_unit_type_from_text(description, voter=user_key)
        if ut is not None and proj is not None and not rieng:
            if store:
                self._store_unittype_media(proj.name, ut.name, fetched)
                # A lone brochure PDF for a model → also transcribe to a grounded .md.
                self._ingest_group_docs(proj.name, fetched, kind="mẫu nhà", default_title=ut.name, nguoi_gui=user_key)
            return [], 0
        # A project DOCUMENT that isn't a model brochure — phân lô, sơ đồ, quy cách bàn giao,
        # phụ lục, tiện ích... — is SHARED project knowledge: transcribe it to a grounded .md so
        # it's re-readable, not read-once-and-forgotten. PDFs always; IMAGES only when they read
        # as a REFERENCE doc (a phân-lô map, not a photo of one căn — that stays on the căn).
        du_an = (proj.name if proj is not None else None) or conv.prop.fields.get("du_an")
        co_anh = any(m.kind == "image" for m in fetched)
        is_ref = bool(store and du_an and co_anh) and self._la_tai_lieu_chung(description)
        to_ingest = [m for m in fetched if m.kind == "pdf" or (is_ref and m.kind == "image")]
        if store and du_an and to_ingest and not rieng:
            for m in to_ingest:
                title = self._doc_title(m.filename, description)
                try:
                    self._ingest_doc_bytes(m.data, m.media_type, du_an,
                                           kind="tài liệu dự án", title=title, nguoi_gui=user_key)
                except (FetchError, KhoTepError, ValueError):
                    pass
            return [], 0
        if store:
            self._chon_can_nhan_anh(conv)
        captured = self._extract(conv)
        if store:
            refs, capped = self._upload_media(
                self._folder_for(conv.active), fetched,
                image_slots=self._max_photos - _image_count(conv.active.media), rieng=rieng,
            )
            conv.active.media += refs
            so_anh = 0 if rieng else _image_count(refs)   # ảnh kho riêng không lên web — không báo khách mua "đã có thêm ảnh"
            tra = getattr(self._convstore, "tra_loi_xin_anh", None)
            if so_anh and tra is not None:   # SRS-5.1zzzzzzz254: khách mua đang chờ thêm ảnh căn này → báo lại khách
                tra(conv.user_key, conv.active.ma_tin, so_anh)
            return captured, capped
        return captured, 0

    def _chon_can_nhan_anh(self, conv: Conversation) -> None:
        """Chủ nhà nhiều căn gửi ảnh lúc lõi đang nói căn khác (SRS-5.1zzzzzzz258, chủ dự án 28/10: "xét trong cả ngữ cảnh mấy câu đó"): ảnh vào
        căn mà NGỮ CẢNH chỉ tới — (1) tin chủ nhà vừa nhắn (≤ 10 phút) gọi tên căn (mã tin / địa chỉ, `_match_listing`); không có thì (2) căn
        khách mua vừa xin thêm ảnh (tin hệ thống mới nhất vừa nhắn chủ nhà). Không có gì chỉ tới thì giữ căn đang nói như cũ."""
        if len(conv.listings) < 2:
            return
        moc = time.time() - 600
        for t in reversed(conv.history[-6:]):
            if t.role == "user" and t.at >= moc and (li := self._match_listing(conv, t.content or "")) is not None:
                conv.active_listing_id = li.listing_id
                return
        lay = getattr(self._convstore, "can_cho_anh", None)
        ma = lay(conv.user_key) if lay is not None else []
        if not ma or conv.active.ma_tin in ma:
            return
        li = next((x for x in conv.listings if x.ma_tin == ma[0]), None)
        if li is not None:
            log.warning("Ảnh chủ nhà: chuyển sang căn khách mua đang xin ảnh")
            conv.active_listing_id = li.listing_id

    @staticmethod
    def _doc_title(filename: str | None, description: str) -> str:
        """A short doc title — from a 'Phụ lục ...' heading the model read, else the filename."""
        m = re.search(r"(Ph[ụu] l[ụu]c[^\n.:*]{0,60})", description or "")
        if m:
            return re.sub(r"\s+", " ", m.group(1)).strip()
        base = (filename or "tài liệu dự án").rsplit(".", 1)[0]
        return re.sub(r"\s+", " ", base).strip() or "tài liệu dự án"

    def _sync_media_folder(self, listing: Listing) -> None:
        """If a listing already has files stored and its computed folder changed (address or
        project captured/corrected AFTER the upload), rename/move the SharePoint folder to
        match — the stable listing_id keeps the folder identity, only the human label moves.
        Best-effort; the stored item_ids stay valid regardless (a move doesn't change them)."""
        if self._media_store is None or not listing.media:
            return
        # Kho Supabase cất theo `<uuid tin>/` — thư mục không bao giờ đổi, và đường dẫn ref mang tên bucket ở đầu. Không bỏ qua thì
        # move_folder (no-op) xong vẫn ghi đè path mất bucket → `_ghi_anh` bỏ tệp, ảnh / sổ đỏ không vào listing_media (SRS-5.1zzzzzzz63).
        if getattr(self._media_store, "thu_muc_can", None) is not None:
            return
        new_folder = self._folder_for(listing)
        old_folder = listing.media[0]["path"].rsplit("/", 1)[0]
        if old_folder == new_folder:
            return
        try:
            self._media_store.move_folder(old_folder, new_folder)
        except KhoTepError:
            return  # leave refs on the old path (item_ids still resolve); retry a later turn
        for ref in listing.media:  # keep refs' folder in sync so the next move computes correctly
            ref["path"] = f"{new_folder}/{ref['filename']}"

    def _upload_media(
        self, folder: str, items: list[FetchedMedia], image_slots: int | None = None, rieng: bool = False
    ) -> tuple[list[dict[str, str]], int]:
        """Upload each fetched file to the kho tệp under `folder`. Returns
        `(refs, n_capped)` — the stored references (the DB keeps ONLY these, never the bytes)
        and how many PHOTOS were skipped because the per-listing cap was reached (so the bot
        can tell the seller). To keep storage cheap (see [[aioi-data-model]]): PHOTOS are
        DOWNSCALED (~10× smaller, 1600px — plenty for a listing display) before upload, and
        `image_slots` caps how many MORE photos this folder may take (None = unlimited);
        PDFs/docs (sổ hồng, brochure) are kept ORIGINAL. Best-effort: a failed upload skipped."""
        if self._media_store is None or not items:
            return [], 0
        refs: list[dict[str, str]] = []
        n_capped = 0
        n_hut = 0
        loai_loi = ""
        for m in items:
            if m.kind == "image":
                if image_slots is not None:
                    if image_slots <= 0:
                        n_capped += 1  # per-listing photo cap reached — skip + count the extras
                        continue
                    image_slots -= 1
                data, media_type = downscale_image(m.data, m.media_type)  # shrink to save storage
            else:
                data, media_type = m.data, m.media_type  # keep documents original
            # Name the file, with an extension matching the (possibly RE-ENCODED) bytes: a
            # downscaled PNG becomes JPEG, so a "mat_tien.png" must be stored as "mat_tien.jpg"
            # or Windows mis-opens it. An unnamed file (Drive mojibake / bare link) gets a
            # content-hash name so many unnamed files don't collide to one and re-sends are
            # idempotent (hash of the STORED bytes).
            ext = extension_for(media_type)
            if m.filename:
                base = m.filename.rsplit(".", 1)[0] if "." in m.filename else m.filename
                filename = base + ext if ext else m.filename
            else:
                filename = f"{m.display_name}_{hashlib.sha1(data).hexdigest()[:8]}{ext}"
            try:
                ref = self._media_store.upload(folder, filename, data, media_type, rieng=rieng)
            except KhoTepError as e:
                # SRS-5.1zzzzzzz541 (audit ECC P1-10): bản trước `continue` trần — Storage chớp (5xx, quá hạn) là ảnh nhà / sổ đỏ mất hẳn,
                # lời bot vẫn dựng như đã nhận đủ, web không có ảnh, admin không thấy giấy tờ, không một dòng log.
                n_hut += 1
                loai_loi = type(e).__name__
                log.warning("Lưu tệp vào kho hụt (%s, kho %s)", loai_loi, "riêng" if rieng else "công khai")
                continue
            refs.append(ref.to_dict())
        if n_hut:
            _ANH_HUT_LUOT.set(_ANH_HUT_LUOT.get() + n_hut)
            ghi = getattr(self._convstore, "_ghi_so_loi", None)
            if ghi is not None:   # không kèm tên tệp / nội dung khách
                ghi("luu anh", f"lưu hụt {n_hut}/{len(items)} tệp vào kho {'riêng' if rieng else 'công khai'} ({loai_loi}) — đã báo khách gửi lại")
        return refs, n_capped

    def _cap_note(self, n_capped: int, conv: Conversation | None = None) -> str:
        """A friendly line telling the seller the photo limit and how many weren't kept.
        Honest about the behavior: we keep the FIRST `max_photos` and skip the rest (no
        swap mechanism yet), so it suggests sending the best shots first."""
        hut = _ANH_HUT_LUOT.get()
        _ANH_HUT_LUOT.set(0)
        cau = ""
        if n_capped > 0:
            cau += (f"\n\n(Mỗi căn em chỉ lưu tối đa {self._max_photos} ảnh cho tin gọn, tải nhanh nha — nên {n_capped} tấm sau em CHƯA lưu ạ. "
                    f"Lần sau anh/chị gửi trước {self._max_photos} tấm ĐẸP NHẤT là đủ đó!)")
        if hut > 0:   # SRS-5.1zzzzzzz541 (audit ECC P1-10): lưu kho hụt thì nói thật, nhờ gửi lại
            cau += (f"\n\n(Có {hut} tệp em lưu chưa được vì kho ảnh đang trục trặc — anh/chị gửi lại giúp em "
                    f"{'tệp đó' if hut == 1 else 'mấy tệp đó'} nha.)")
        if not cau:
            return ""
        return _xung_ho_cau(cau, *self._goi_toi(conv)) if conv is not None else cau

    def _apply_text_to_listing(self, listing: Listing, text: str) -> list[str]:
        """Extract structured fields straight into ONE listing's Property from arbitrary
        text (a media-group's description) — used when the target isn't necessarily the
        seller's currently-active listing (see `_group_media_batch`)."""
        if not text.strip():
            return []
        data = self._provider.extract(EXTRACTION_SYSTEM, [Message("user", text)], extraction_schema())
        data.pop("is_new_listing", None)  # listing boundaries are already decided by the grouping
        if data.pop("is_rental", False):
            listing.prop.is_rental = True
        data.pop("seller_role", None)  # a media group doesn't speak for who the seller is
        return listing.prop.update({k: v for k, v in data.items() if isinstance(v, str)})

    def _group_media_batch(
        self,
        conv: Conversation,
        fetched: list[FetchedMedia],
        urls: list[str],
        user_key: str,
        now: float,
    ) -> tuple[str, list[str]]:
        """A batch of >1 files may be several different căn, ảnh chung of the project, or
        ảnh for a căn already in the basket — read filenames+folder name+image content
        TOGETHER and route each group to the right place (never guess silently; ask to
        verify when unsure) instead of blending everything into one listing."""
        labels = [(m.filename if _ten_tep_that(m.filename) else None) or f"{'ảnh' if m.kind == 'image' else 'tài liệu'} {i}"
                  for i, m in enumerate(fetched, 1)]
        folder_name = next((n for u in urls if (n := self._folder_name(u))), None)
        basket_labels = [li.label() for li in conv.listings]
        instruction = build_media_group_instruction(conv.assistant.name, folder_name, basket_labels)
        result = self._provider.group_media(
            [(m.data, m.media_type) for m in fetched], labels, instruction, media_group_schema()
        )
        groups = [g for g in (result.get("nhom") or []) if g.get("tep")]

        if len(groups) <= 1:  # not actually multiple căn — treat as the old single-blob read
            active_prop = conv.active.prop if conv.active else None
            missing = active_prop.missing_fields() if active_prop else []
            next_f = missing[0] if missing else None
            instruction = build_media_read_instruction(
                conv.assistant.name,
                pending_question=self._pending_seller_question(conv),
                prop=active_prop,
                next_field=next_f,
                cau_em_vua_nhan=self._cau_em_vua_nhan(conv),   # SRS-5.1zzzzzzz423
            ) + khoi_xung_ho(_detect_customer_pronoun(conv), conv.assistant.name, _xung_ho_doan(conv))   # SRS-5.1zzzzzzz253
            description = self._provider.describe_media(
                [(m.data, m.media_type) for m in fetched], instruction
            ).strip()
            names = ", ".join(labels)
            # A pure DATA page (bảng giá/thông số): extract the data, abandon the image.
            data_only = bool(groups and groups[0].get("chi_luu_du_lieu"))
            # Ảnh chụp THẬT (không giấy tờ, không trang dữ liệu): lời AI tả ảnh vào lịch sử với dấu riêng — lượt lập thao tác
            # không lấy nó làm bằng chứng ô tin (SRS-5.1zzzzzzz73; 19/10 "nhà mới xây" suy từ ảnh thành ô tin rồi lên bài).
            anh_chup = bool(groups) and groups[0].get("giay_to") is False and not data_only
            dau = DAU_TA_ANH_CHUP if anh_chup else "[Khách gửi"
            conv.history.append(Turn(
                "user",
                f"{dau} {len(fetched)} tệp ({names}). Nội dung em đọc được từ tài liệu của khách:]\n{description}",
                now,
            ))
            # SRS-5.1zzzzzzz544 (audit ECC chat Zalo P0-1): album gom ra MỘT nhóm từng cất vào kho CÔNG KHAI bất kể cờ giấy tờ — hai trang sổ
            # gửi cùng lúc lên `listing-public`, hiện web + gửi khách mua. Cùng luật nhánh nhiều nhóm: không chắc là ảnh chụp thật (thiếu cờ
            # cũng vậy) thì cất RIÊNG (§5) — kể cả nhóm AI xếp `pham_vi` chung / mẫu nhà (SRS-5.1zzzzzzz545: tài liệu dự án không mang cờ giấy tờ
            # thì AI đánh `giay_to: false`, vẫn vào kho dự án như cũ).
            captured, capped = self._route_readout_media(
                conv, description, fetched, user_key, store=not data_only, rieng=not anh_chup)
            tail = _xung_ho_cau("\n\n(Em đã lấy thông tin từ tài liệu, không cần lưu ảnh bảng dữ liệu nha.)", *self._goi_toi(conv)) if data_only else ""
            return (self._hoi_trung_ten(conv, f"{description}{tail}") + self._cap_note(capped, conv), captured)

        # Multiple groups: route each — "chung" enriches the shared project, "can_da_co"
        # updates an EXISTING basket listing, "can_moi" fills the empty starter listing
        # first then creates a fresh one per additional group (same pattern as CSV import).
        by_label = dict(zip(labels, fetched))  # group's "tep" filenames -> the fetched bytes
        captured: list[str] = []
        used_active = False
        summary: list[str] = []
        total_capped = 0
        known_project = conv.active.prop.fields.get("du_an")
        for g in groups:
            scope = g.get("pham_vi")
            files = ", ".join(g.get("tep") or [])
            mo_ta = (g.get("mo_ta") or "").strip()
            items = [by_label[f] for f in (g.get("tep") or []) if f in by_label]
            # A pure DATA page (bảng giá/thông số): keep the extracted data, abandon the image.
            data_only = bool(g.get("chi_luu_du_lieu"))
            giay_to = g.get("giay_to") is not False   # thiếu cờ → coi như giấy tờ, cất RIÊNG (an toàn hơn lộ ảnh sổ, §5)
            # OPEN-53 (SRS-5.1zzzzzzz241): ảnh AI chấm không phải ảnh thật của căn → không lưu (không tính điểm, không lên web).
            khong_phai_can = g.get("khong_phai_anh_can") is True and not giay_to and not data_only
            store_items = [] if (data_only or khong_phai_can) else items
            tag = (" (chỉ lấy dữ liệu, không lưu ảnh)" if data_only
                   else " (ảnh không giống ảnh chụp thật của căn — em chưa đưa vào tin)" if khong_phai_can else "")
            if scope == "chung":
                project = self.register_project_from_text(mo_ta, project_name=known_project, voter=user_key)
                self.register_unit_type_from_text(mo_ta, voter=user_key)
                folder = f"{project.name}/_Chung" if project else "_Chung/Chua_ro_du_an"
                self._upload_media(folder, store_items)  # no listing — project-level
                # A project-level DOCUMENT (phân lô, quy hoạch...) → grounded .md for Q&A later.
                docs = [] if data_only else self._ingest_group_docs(
                    project.name if project else None, items, kind="tài liệu chung", nguoi_gui=user_key)
                doc_note = f" — đã lưu tài liệu để tra cứu: {', '.join(docs)}" if docs else ""
                summary.append(f"📁 Thông tin CHUNG dự án ({files}){tag}{doc_note}:\n{mo_ta}")
            elif scope == "mau_nha":
                # A house-model brochure (mẫu nhà) — belongs to the UnitType, shared by every
                # unit of the model, NOT to any one căn.
                project = self.register_project_from_text(mo_ta, project_name=known_project, voter=user_key)
                ut = self.register_unit_type_from_text(mo_ta, voter=user_key)
                docs: list[str] = []
                if ut is not None and project is not None:
                    self._store_unittype_media(project.name, ut.name, store_items)
                    # The brochure PDF → a grounded .md titled by the model, so "mẫu này mấy
                    # tầng, mặt tiền bao nhiêu?" can be answered from the document later.
                    if not data_only:
                        docs = self._ingest_group_docs(
                            project.name, items, kind="mẫu nhà", default_title=ut.name, nguoi_gui=user_key)
                doc_note = f" — đã lưu tài liệu để tra cứu: {', '.join(docs)}" if docs else ""
                summary.append(f"🏗️ Mẫu nhà{' ' + ut.name if ut else ''} ({files}){tag}{doc_note}:\n{mo_ta}")
            elif scope == "can_da_co":
                idx = g.get("chi_so_can_da_co")
                target = (conv.listings[idx - 1] if isinstance(idx, int) and 1 <= idx <= len(conv.listings)
                          else conv.active)
                if giay_to:   # SRS-5.1zzzzzzz432: ảnh sổ trong lô ảnh cũng ghi trạng thái giấy tờ (trước khi ghi ô từ mô tả)
                    ghi_trang_thai_so(target.prop.fields, g.get("loai_giay_to"))
                if giay_to or data_only:   # ảnh chụp thật: lời AI TẢ ảnh không phải lời khách → không sinh ô tin (SRS-5.1zzzzzzz73)
                    captured += self._apply_text_to_listing(target, mo_ta)
                refs, capped = self._upload_media(
                    self._folder_for(target), store_items,
                    image_slots=self._max_photos - _image_count(target.media), rieng=giay_to)
                target.media += refs
                total_capped += capped
                summary.append(f"🏠 Cập nhật căn: {target.label()} ({files}){tag}:\n{mo_ta}")
            else:  # "can_moi"
                target = conv.active if not used_active and self._listing_empty(conv.active) else conv.new_listing()
                used_active = True
                if giay_to:   # SRS-5.1zzzzzzz432
                    ghi_trang_thai_so(target.prop.fields, g.get("loai_giay_to"))
                if giay_to or data_only:   # ảnh chụp thật: lời AI TẢ ảnh không phải lời khách → không sinh ô tin (SRS-5.1zzzzzzz73)
                    captured += self._apply_text_to_listing(target, mo_ta)
                refs, capped = self._upload_media(
                    self._folder_for(target), store_items,
                    image_slots=self._max_photos - _image_count(target.media), rieng=giay_to)
                target.media += refs
                total_capped += capped
                summary.append(f"🆕 Căn mới: {target.label()} ({files}){tag}:\n{mo_ta}")
        if self._convstore is not None:
            self._convstore.save(conv)

        reply = (
            f"{len(fetched)} tệp chia thành {len(groups)} nhóm:\n\n"
            + "\n\n".join(summary)
            + _xung_ho_cau("\n\nAnh/chị xem giúp em tách vậy có đúng không, có căn nào bị gộp/lẫn không ạ?", *self._goi_toi(conv))
            + self._cap_note(total_capped, conv)
        )
        reply = self._hoi_trung_ten(conv, reply)  # a group named a near-miss project → ASK
        return reply, captured

    # --- internals -------------------------------------------------------

    @staticmethod
    def _tach_tin_ban_thue(conv: Conversation) -> str | None:
        """Mở tin thứ hai cho CÙNG căn ở loại giao dịch kia (OPEN-59 a, SRS-5.1zzzzzzz241): chép ô của căn (trừ giá / ô riêng của loại giao
        dịch), hai tin trỏ nhau qua `_cung_can` (DB: `listings.cung_can_id`). Căn đã có giá thì chuyển sang tin mới để hỏi giá loại kia.
        Trả "thue" / "ban" = loại tin vừa mở; None khi căn đã có tin cặp."""
        goc = conv.active
        if goc.prop.fields.get("_cung_can") or not any(not k.startswith("_") and v for k, v in goc.prop.fields.items()):
            return None
        o = {k: v for k, v in goc.prop.fields.items() if not k.startswith("_") and k not in O_GIA_RIENG_LOAI_GD}
        cap = Listing(prop=Property(loai_hinh=goc.prop.loai_hinh, is_rental=not goc.prop.is_rental, fields=o),
                      history_start=len(conv.history))
        cap.prop.fields["_cung_can"] = goc.listing_id
        goc.prop.fields["_cung_can"] = cap.listing_id
        conv.listings.append(cap)
        if goc.prop.fields.get("gia"):
            conv.active_listing_id = cap.listing_id
        return "thue" if cap.prop.is_rental else "ban"

    @staticmethod
    def _is_stub_listing(li: Listing) -> bool:
        """A listing with nothing that identifies a real property — no mã số căn, no address, no
        price. (Loại hình / dự án alone don't make it a real căn.)"""
        f = li.prop.fields
        return not (f.get("ma_so_can") or f.get("dia_chi") or f.get("gia"))

    def _drop_stub_listings(self, conv: Conversation) -> None:
        """Remove the leftover empty STARTER listing (a blank Listing() every conversation opens
        with, that once lingered as junk 'căn 1 · nha_pho' in the rổ) once REAL căn exist — but
        never drop the one the seller is actively building (bản anh Luận, SRS-5.1zzzzzzz51: bản 16/10 bỏ cả căn đang khai
        khi nó chưa có địa chỉ / giá, nên căn thứ hai vừa nói loại hình + diện tích mất ở lượt kế)."""
        if not any(not self._is_stub_listing(li) for li in conv.listings):
            if not conv.listings:
                conv.listings = [Listing()]
                conv.active_listing_id = conv.listings[0].listing_id
            return  # nothing real yet — the seller is still starting their first căn
        kept = [li for li in conv.listings
                if not self._is_stub_listing(li) or li.listing_id == conv.active_listing_id]
        if len(kept) != len(conv.listings):
            conv.listings = kept or [Listing()]
        if all(li.listing_id != conv.active_listing_id for li in conv.listings):
            conv.active_listing_id = conv.listings[-1].listing_id

    def _trang_thai_web(self, conv: Conversation) -> dict | None:
        """Trạng thái THẬT của tin đang nói trên web (kho Supabase). Kho không có khái niệm web → None (giữ lời cũ); có nhưng đọc
        lỗi → {"len_web": None}: bot nói trung tính, không bịa "đã đăng". Ghi lượt này xuống trước để trigger DB tính trên dữ liệu
        mới nhất (khách vừa bổ sung phường → tin lên ngay, bot báo đúng)."""
        doc = getattr(self._convstore, "trang_thai_tin", None)
        if doc is None:
            return None
        try:
            with _do(conv, "ghi_kho"):
                self._convstore.save(conv)
                web = doc(conv) or {"len_web": None}
        except Exception as e:  # noqa: BLE001
            log.warning("trang_thai_web lỗi: %s", e)
            return {"len_web": None}
        if "gia" in (web.get("thieu") or []) and conv.prop.fields.get("gia"):
            # SRS-5.1zzzzzzz520 (bản anh Luận, FDA nhận diện 9: giá tính bằng vàng): chủ ĐÃ cho giá mà DB không quy ra tiền (`parse_vnd` trả
            # null với "50 cây vàng") — bản trước bot hỏi lại "giá bao nhiêu". Nay hỏi chủ mức đó quy ra khoảng bao nhiêu tiền; bot không tự quy.
            web["gia_chua_quy"] = str(conv.prop.fields["gia"])[:60]
            conv.y_luot["_gia_chua_quy"] = True   # lưới soát ô hỏi: lượt này được hỏi ô giá dù ô đã có chữ (`_o_duoc_hoi`)
        if "phuong" in (web.get("thieu") or []):
            # SRS-5.1zzzzzzz359 (chủ dự án 02/11: phường "gắn lên bản đồ để biết chứ không hỏi khách"; ca thật 01–02/11: khách duyệt "Ok" → bot
            # "Chỉ cần thêm phường là em đưa tin lên web ngay… nhà anh thuộc phường nào ạ?"; "ừ đăng đi em" → "em tra ra khu này là Xã Nhà Bè,
            # nhà anh thuộc xã này đúng không?"). Bản trước (SRS-212 / 213 / 214 / 228): hỏi phường tới 2 lần, ghi tạm "A / B", rồi mới báo admin.
            # Nay: hệ thống tra ra ĐÚNG MỘT phường thì ghi luôn; không ra thì báo người phụ trách MỘT lần — không hỏi khách, không nói "thiếu phường".
            f = conv.prop.fields
            ung_vien = self._goi_y_phuong(conv)
            chia = self._phuong_chia(conv)   # khách nói phường cũ đã chia: phường hệ thống ghi phải là một trong các phường mới đó
            if len(ung_vien) == 1 and (not chia or ung_vien[0] in chia):
                f["phuong"] = ung_vien[0]
                f["_phuong_he_thong"] = "kho"
                conv.y_luot["_phuong_vua_tra"] = ung_vien[0]
                web["thieu"] = [o for o in (web.get("thieu") or []) if o != "phuong"]
                return web
            # SRS-5.1zzzzzzz411 (ca test 11/11: "Trần Bình Trọng, quận 5" không số nhà → báo admin ngay): đường đi qua nhiều phường mà khách
            # chưa cho số nhà thì hỏi số nhà MỘT lần (không nhắc chữ phường); có số nhà rồi `_phuong_tu_dia_chi` tra lại. Vẫn không ra → báo admin.
            # Số nhà chỉ định vị được khi có tên đường (SRS-5.1zzzzzzz446: căn hộ trong dự án không có đường — bản trước vẫn hỏi số nhà, chủ căn hộ
            # không có gì để đáp, tin kẹt). Không có đường thì sang báo người phụ trách.
            co_so = getattr(self._dia_danh, "co_so_nha", None)
            if f.get("duong") and co_so and not co_so(f.get("dia_chi")) and not f.get("_da_hoi_so_nha"):
                f["_da_hoi_so_nha"] = "1"
                web["hoi_so_nha"] = True
                return web
            # SRS-5.1zzzzzzz530 (audit luồng rao bán 20/11, kịch bản E: đất "Thuận An" không tên đường, khách duyệt → bot "đang hoàn tất", tin kẹt
            # chờ admin): chưa có tên đường (và không phải căn trong dự án) thì hỏi tên đường MỘT lần — DB tự gắn phường từ quận + đường
            # (trigger trg_z_listings_phuong_tu_duong, chủ dự án 20/11 "có quận và đường thì gắn vào map ra phường"). Không hỏi chữ phường.
            # Chỉ ở lượt khách ĐÃ duyệt (bắn thử E 20/11: cờ bị đốt ở lượt bổ sung "sổ riêng" — prompt lượt đó không có nhánh hỏi đường — tới lượt
            # "đăng đi" thì rơi về "báo người phụ trách").
            da_duyet = conv.duyet_luot == "dong_y" or (f.get("_duyet_ban") and not cho_duyet_ban_nhap(conv))
            if da_duyet and not f.get("duong") and not f.get("du_an") and not f.get("_da_hoi_duong"):
                f["_da_hoi_duong"] = "1"
                web["hoi_duong"] = True
                return web
            web["phuong_bao_admin"] = True
            if da_duyet and not f.get("_phuong_bao_admin") and not conv.y_luot.get("can_nguoi_that"):   # SRS-5.1zzzzzzz530: chưa duyệt thì chưa báo admin
                f["_phuong_bao_admin"] = "1"
                conv.y_luot["bao_admin_he_thong"] = True
                conv.y_luot["can_nguoi_that"] = ("Hệ thống chưa tự xác định được phường (bản đồ / kho đường) — nhờ admin tra và điền phường ở Sửa "
                                                 "tin: " + ", ".join(str(f[k]) for k in ("du_an", "duong", "dia_chi", "phuong", "quan") if f.get(k)))
        return web

    def _phuong_moi_cua_cu(self, conv: Conversation) -> str | None:
        """Phường MỚI duy nhất của phường cũ đánh số khách nói ("phường 2" Quận 8 → Phường Chánh Hưng), hoặc None (SRS-5.1zzzzzzz220)."""
        tra = getattr(self._dia_danh, "phuong_cu_moi", None)
        if tra is None:
            return None
        try:
            return tra(conv.prop.fields.get("phuong"), conv.prop.fields.get("quan"))
        except Exception as e:  # noqa: BLE001 — tra địa danh là phần thêm
            log.warning("phường mới của phường cũ: lỗi %s", e)
            return None

    def _phuong_chia(self, conv: Conversation) -> list[str]:
        """Các phường MỚI mà phường cũ khách nói bị chia về (≥ 2, `TraDiaDanh.phuong_cu_chia`, cần quận); không chia / kho hỏng → []."""
        chia = getattr(self._dia_danh, "phuong_cu_chia", None)
        if not chia:
            return []
        f = conv.prop.fields
        try:
            ds = list(chia(f.get("phuong"), f.get("quan")) or [])
        except Exception as e:  # noqa: BLE001
            log.warning("phuong_cu_chia lỗi: %s", e)
            return []
        return ds if len(ds) >= 2 else []

    def _ung_vien_phuong(self, conv: Conversation, web: dict) -> list[str]:
        """Phường ứng viên (tên đầy đủ) để ghi tạm cả hai khi khách không chọn (SRS-5.1zzzzzzz214 mục 8): kho đường / hẻm trước, không có thì các
        phường mới mà phường cũ đánh số khách nói bị chia về (`TraDiaDanh.phuong_cu_chia`). Kho hỏng → []."""
        ph = list(web.get("goi_y_phuong") or [])
        if ph:
            return ph
        chia = getattr(self._dia_danh, "phuong_cu_chia", None)
        if not chia:
            return []
        f = conv.prop.fields
        try:
            return list(chia(f.get("phuong"), f.get("quan")) or [])
        except Exception as e:  # noqa: BLE001
            log.warning("phuong_cu_chia lỗi: %s", e)
            return []

    def _phuong_tu_dia_chi(self, conv: Conversation, captured: list[str]) -> list[str]:
        """Phường do HỆ THỐNG xác định, không hỏi khách (SRS-5.1zzzzzzz359, chủ dự án 02/11: "tên phường mới, tên phường cũ được tự động chuyển
        thành phường mới bằng cách gắn lên bản đồ để biết chứ không hỏi khách"; trước đó SRS-236: tra số nhà, "search không được mới hỏi").
        Chạy khi chưa có phường, hoặc khách nói phường CŨ đã chia về nhiều phường mới (phường cũ → MỘT phường mới thì kho / prompt đã đổi tên,
        SRS-220). Thứ tự: (1) bản đồ ra ĐÚNG số nhà (`phuong_theo_so_nha`); (2) toạ độ điểm hẻm / Nominatim → RPC `phuong_tai_diem`
        (`phuong_theo_toa_do`; RPC chưa có thì bỏ qua); (3) kho hẻm / kho đường chỉ đi qua MỘT phường. Phường cũ đã chia: kết quả phải là một
        trong các phường mới của nó. Không ra → để trống; cổng web báo người phụ trách (`_trang_thai_web`). Ghi ô với `_phuong_he_thong`
        (kho ghi `ward_source = suy_doan`) — ngoại lệ có chủ đích của "ô tin chỉ ghi điều khách nói" (SRS-73). Mỗi địa chỉ tra một lần
        (`_phuong_tra_dc`); khách đổi địa chỉ thì phường hệ thống ghi theo địa chỉ cũ bị gỡ để tra lại."""
        f = conv.prop.fields
        dc = str(f.get("dia_chi") or "").strip()
        khoa = dc or f"đường:{f.get('duong') or ''}"   # chỉ có tên đường (chưa số nhà) cũng tra (bước kho đường, SRS-5.1zzzzzzz359)
        if "phuong" in captured:
            f.pop("_phuong_he_thong", None)   # khách tự nói phường lượt này: phường là của khách, không gỡ theo địa chỉ nữa
            f.pop("_phuong_tra_dc", None)     # phường cũ khách vừa nói có thể đã chia — tra lại
        if f.get("_phuong_he_thong") and f.get("_phuong_tra_dc") != khoa:
            f.pop("phuong", None)
            f.pop("_phuong_he_thong", None)
        chia = self._phuong_chia(conv) if f.get("phuong") else []
        if (f.get("phuong") and not chia) or not f.get("duong") or f.get("_phuong_tra_dc") == khoa:
            return []
        f["_phuong_tra_dc"] = khoa
        nguon, p = "", None
        try:
            tra = getattr(self._dia_danh, "phuong_theo_so_nha", None)
            p = tra(dc, f.get("duong"), f.get("quan")) if (tra and dc) else None
            nguon = "so_nha"
            if not p:
                tra = getattr(self._dia_danh, "phuong_theo_toa_do", None)
                p, nguon = (tra(dc, f.get("duong"), f.get("quan")) if tra else None), "toa_do"
            if not p:
                hem = phuong_kho_hem(self._dia_danh, {**f, "phuong": ""})
                if not hem:
                    d = self._dia_danh.duong(f.get("duong"), f.get("quan"))
                    hem = list(d["phuong"]) if d else []
                    nguon = "duong"
                else:
                    nguon = "hem"
                p = hem[0] if len(hem) == 1 else (next(iter(set(hem) & set(chia))) if chia and len(set(hem) & set(chia)) == 1 else None)
        except Exception as e:  # noqa: BLE001 — tra hỏng thì để trống, cổng web báo người phụ trách
            log.warning("phường từ địa chỉ: lỗi %s", e)
            return []
        if not p or (chia and p not in chia):
            return []
        log.warning("Phường từ địa chỉ: %s (%s)", p, nguon)
        f["_phuong_he_thong"] = nguon
        conv.y_luot["_phuong_vua_tra"] = p
        return conv.prop.update({"phuong": p})

    def _goi_y_phuong(self, conv: Conversation) -> list[str]:
        """Phường kho đường / kho hẻm tra được cho địa chỉ khách nói (1–4 phường) — để bot kể cho khách chọn, không tự bịa tên."""
        f = conv.prop.fields
        if self._dia_danh is None or not f.get("duong"):
            return []
        try:
            ph = phuong_kho_hem(self._dia_danh, f)
            if not ph:
                d = self._dia_danh.duong(f.get("duong"), f.get("quan"))
                ph = list(d["phuong"]) if d else []
        except Exception as e:  # noqa: BLE001 — tra kho hỏng thì không gợi ý, không làm hỏng lượt
            log.warning("goi_y_phuong lỗi: %s", e)
            return []
        if not ph:
            # SRS-5.1zzzzzzz233 (chat chị Ngân 28/10: "Bình Hưng Hòa A" cũ chia về Bình Hưng Hòa / Bình Trị Đông, kho đường không có Bình Long —
            # bot hỏi trống "tên phường mới" rồi xin lại số nhà đã có): kể các phường mới mà phường cũ khách nói bị chia về.
            ph = self._ung_vien_phuong(conv, {})
        return ph if 1 <= len(ph) <= 4 else []

    def _build_result(
        self, conv: Conversation, reply: str, captured: list[str], now: float
    ) -> TurnResult:
        self._drop_stub_listings(conv)   # clean up the blank starter once real căn exist
        if self._convstore is not None:  # persist the listing after every turn
            # Kho có lưu nền (Supabase) → lần lưu cuối của lượt không chặn lời gửi khách (SRS-5.1zzzzzzz92); kho khác lưu ngay.
            luu_nen = getattr(self._convstore, "luu_nen", None)
            with _do(conv, "ghi_kho"):
                (luu_nen or self._convstore.save)(conv)
        timeliness = self._timeliness(conv, now)
        completeness = conv.prop.completeness()  # the active listing (độ đủ ô — trường `completeness` của bridge giữ nghĩa cũ)
        prop_score = g.property_score(do_du_tin(conv.active, self._anh_du()), timeliness)   # SRS-5.1zzzzzzz423: điểm tin có phần ảnh
        # User score aggregates across the WHOLE basket (SRD §IV: avg of property scores ×
        # scale bonus) — more listings → scale bonus, the point of growing the rổ hàng.
        all_scores = [g.property_score(do_du_tin(li, self._anh_du()), timeliness) for li in conv.listings]
        u_score = g.user_score(all_scores, num_listings=len(conv.listings))
        hang = self._hang(conv.user_key, u_score, moi=True) if conv.role != "buyer" else g.tier_for(u_score).value
        missing = conv.prop.missing_fields()
        next_f = (
            conv.buyer_lead.next_question_field()
            if conv.role == "buyer" and conv.buyer_lead
            else (missing[0] if missing else None)
        )
        return TurnResult(
            reply=reply,
            assistant_name=conv.assistant.name,
            captured=captured,
            next_field=next_f,
            user_type=conv.user_type.value,
            is_listing_post=conv.prop.summary_ready(),
            completeness=completeness,
            property_score=prop_score,
            user_score=u_score,
            tier=hang,
            role=conv.role,
            lead=conv.buyer_lead,
            can_nguoi_that=conv.y_luot.get("can_nguoi_that") if isinstance(conv.y_luot.get("can_nguoi_that"), str) else None,
            tha_tim=bool(conv.y_luot.get("tha_tim")) or bool(set(captured) & CAC_O_DIA_CHI),
            xin_danh_gia=bool(conv.y_luot.get("xin_danh_gia")),
            danh_gia=conv.y_luot.get("danh_gia"),
            xin_anh=list(conv.y_luot.get("xin_anh") or []),
            ban_ve=list(conv.y_luot.get("ban_ve") or []),
            chu_thich=che_do_test.chu_thich(conv, captured, next_f, so_token.tong_luot(),
                                           {"property_score": prop_score, "user_score": u_score, "tier": hang,
                                            "completeness": completeness}) if che_do_test.bat() else "",
        )

    def _match_listing(self, conv: Conversation, ref: str) -> Listing | None:
        """Resolve a seller's textual reference to an EXISTING basket listing — by unit code
        number (e.g. "42" ↔ ma_so_can "căn số 42") first, then by address token overlap (a
        partial "căn ở Trương Đình Hội" matches "198A/22 Trương Đình Hội"). None if no match."""
        ma = ref.strip().lstrip("#").upper()
        for li in conv.listings:   # SRS-5.1zzzzzzz257: mã tin trên web (#7B9DED51 = 8 ký tự đầu id) — khối câu khách hỏi chủ nhà nêu mã này
            if ma and li.ma_tin == ma:
                return li
        vung = [li for li in conv.listings if _goi_dung_vung(li, ref)]
        ref = re.sub(r"(?i)\b(?:quận|quan|phường|phuong|q\.?)\s*\d+\b", " ", ref)   # SRS-5.1zzzzzzz559: số quận / phường không phải mã căn
        ref_nums = set(re.findall(r"\d+", ref))
        if ref_nums:
            for li in conv.listings:
                if set(re.findall(r"\d+", li.prop.fields.get("ma_so_can") or "")) & ref_nums:
                    return li
        ref_tokens = set(normalize_project_name(ref).split())
        for li in conv.listings:
            # SRS-5.1zzzzzzz308: căn mở từ tin nhắn hai căn chỉ có ô `duong` (không `dia_chi`) — "căn Phạm Hùng" phải tìm ra căn đó.
            f = li.prop.fields
            tu = lambda *o: set(normalize_project_name(" ".join(str(f[k]) for k in o if f.get(k))).split())
            if len(ref_tokens & ((tu("dia_chi") - tu("quan", "phuong")) | tu("duong"))) >= 2:
                return li
        return vung[0] if len(vung) == 1 else None   # chỉ gọi quận / phường: nhận khi đúng một căn ở đó (SRS-5.1zzzzzzz559)

    def _dich_lac(self, conv: Conversation, targets: list[str], fields: dict) -> list[str] | None:
        """Sửa ô mà căn khách gọi không khớp căn nào trong rổ từ 2 căn → nhãn các căn để hỏi lại, không ghi nhầm vào căn đang nói
        (SRS-5.1zzzzzzz559). Căn đang khai còn trống mà lượt này khách cho mã / đường / khu vực thì đích chính là nó → None."""
        that = [li for li in conv.listings if not self._is_stub_listing(li)]
        dang = conv.active.prop.fields
        if len(that) < 2 or not targets or self._resolve_targets(conv, targets) or self._is_stub_listing(conv.active) or any(
                fields.get(k) and not dang.get(k) for k in ("ma_so_can", "dia_chi", "duong", "quan", "phuong")):
            return None
        return [li.label() for li in that]

    def _unlist_listings(self, conv: Conversation, keep: list[str], drop: list[str],
                         clear: bool = False, status: str = KHONG_RAO) -> int:
        """AOND NEVER deletes data. 'bỏ/xóa/chỉ giữ' only flips a listing's STATUS (default
        'không rao' — hidden but kept, rao-able again anytime); the row and its media stay.
        `clear` = unlist the WHOLE basket, `keep` = unlist every OTHER coded listing, `drop` =
        unlist the named căn. Returns how many listings were affected."""
        keep_ids = {li.listing_id for c in keep if (li := self._match_listing(conv, c))}
        drop_ids = {li.listing_id for c in drop if (li := self._match_listing(conv, c))}

        def targeted(li: Listing) -> bool:
            if self._listing_empty(li):
                return False                       # a blank starter has nothing to unlist
            if clear:
                return True
            if li.listing_id in drop_ids:
                return True
            if keep:  # keep-only: unlist other CODED listings; leave code-less ones alone
                return li.listing_id not in keep_ids and bool(li.prop.fields.get("ma_so_can"))
            return False

        n = 0
        for li in conv.listings:
            if targeted(li):
                li.dat_trang_thai(status)          # data + media kept; just hidden from active rao
                n += 1
        if self._convstore is not None:
            self._convstore.save(conv)             # persists the status change — deletes nothing
        return n

    def _extract(self, conv: Conversation) -> list[str]:
        """Plan-then-execute: ask the model for an ordered LIST OF OPERATIONS on the basket,
        then run each deterministically. Returns the changed field names (for media-sync). The
        structural receipts (what was cleared/removed/added) are stashed on the conv so the
        reply layer can confirm the true result."""
        captured, conv.last_receipts = self._plan_and_apply(conv)
        return captured

    def _plan_and_apply(self, conv: Conversation) -> tuple[list[str], list[tuple]]:
        return self._ap_dung_ke_hoach(conv, self._lap_ke_hoach(conv))

    def _lap_ke_hoach(self, conv: Conversation, gop: bool = False) -> dict:
        """Lượt AI lập thao tác: đọc tin khách theo nghĩa, ghi các thuộc tính hội thoại (vai, ý mua / bán, duyệt, hỏi về,
        xưng hô, y_luot) và TRẢ kế hoạch — chưa đụng rổ hàng (`_ap_dung_ke_hoach`). `gop`: lượt chat thường (`_handle`) — người bán đi vòng
        agent gộp (SRS-5.1zzzzzzz371); đường ảnh / tệp giữ form."""
        if not PHIA_MUA_BAT and conv.role == "buyer":   # SRS-5.1zzzzzzz526: phía mua tắt — hội thoại mua cũ đọc bằng đường người bán
            conv.role, conv.vong_mua = "unknown", None
        # With a BASKET (>1 căn) the seller acts on ONE căn per message, but a reference may span
        # turns ("...phải nó không?" → "nó đó em") — so read from just AFTER the PREVIOUS user
        # turn: the latest user line plus the bot's question(s) right before it (confirm context),
        # WITHOUT re-including earlier user ACTIONS (which would re-trigger old ops). A single
        # listing still reads its full slice so data accumulates across turns.
        multi = len(conv.listings) > 1
        src = self._plan_window(conv) if multi and conv.history else conv.messages()
        # Give the planner the SAME memory the reply gets: the project's price list + phân lô +
        # the basket — so it resolves "căn Cosmo"/"căn góc lớn nhất" to a real mã lô (with its
        # data) instead of fabricating a blank căn. When the reference needs a guess it isn't
        # sure of, it leaves operations empty so the reply can confirm first.
        project = self.project_for(conv.prop, conv)
        gon = _form_mua_gon(conv)
        ban_gon = not gon and _form_ban_gon(conv)   # SRS-5.1zzzzzzz303: người bán đọc bằng form bỏ phần việc khách mua
        if gop and conv.role == "unknown":
            # SRS-5.1zzzzzzz511 (FDA một hồ sơ, docs/fda-boa-mot-ho-so.md): vai CHƯA rõ (thường là tin đầu) đi thẳng vòng agent theo số khách
            # nhắn — số tư vấn: vòng mua, số ký gửi: vòng bán. Vòng đọc ra ý ngược vai (bán ở vòng mua, mua ở vòng bán) thì đọc lại bằng
            # vòng phía kia như dưới. Thay đọc nhanh + form đầy đủ (SRS-406): tin đầu 4 lượt gọi → 2.
            gon = conv.so_nhan == SO_TU_VAN
            ban_gon = not gon
        form = OPERATIONS_SYSTEM_MUA if gon else OPERATIONS_SYSTEM_BAN if ban_gon else OPERATIONS_SYSTEM
        system = (form   # SRS-5.1zzzzzzz293: khách mua đọc bằng form gọn
                  + RANH_GIOI_CACHE + self._project_memory_block(project, conv))   # SRS-5.1zzzzzzz166: phần cố định chung mọi khách
        if project is not None and project.docs_cho(conv.user_key):
            system += (
                "KHI LẬP THAO TÁC từ bộ nhớ: khi khách rõ ràng THÊM/nhắc một căn CÓ trong bảng "
                "giá, tạo op 'add' và điền LUÔN mã lô + mẫu nhà + giá + diện tích lấy từ bộ nhớ. "
                "NHƯNG nếu phải SUY LUẬN mà chưa chắc (căn 'góc', 'lớn nhất', 'view'...), để "
                "operations RỖNG — phần trả lời sẽ hỏi xác nhận; chỉ 'add' sau khi khách xác nhận.\n"
            )
        system += self._basket_block(conv)
        so_luot = SO_TU_VAN if conv.so_nhan == SO_TU_VAN else "ky_gui"
        doi = conv.so_vai is not None and conv.so_vai != so_luot and conv.role in ("buyer", "seller")
        system += khoi_so_dang_nhan(so_luot == SO_TU_VAN,   # SRS-5.1zzzzzzz417: số đang nhắn là dữ kiện của lượt đọc ý
                                    ("tìm mua / thuê" if conv.role == "buyer" else "gửi bán / cho thuê") if doi else None,
                                    mo_lai=_mua_cu_mo_lai(conv))   # SRS-5.1zzzzzzz461
        if conv.listing_proposed and conv.role != "buyer":   # chủ nhà đang nói chuyện MUA: "ok" không phải duyệt tin (SRS-5.1zzzzzzz560)
            # Duyệt bản nháp đọc theo TRẠNG THÁI, không theo vị trí tin (SRS-5.1zzzzzzz87): chat chị N. 20/10 — bot tự hỏi "xác nhận
            # giúp em bản tin đã ổn" thì tin ngay trước không còn là bản nháp, "ổn" / "ok" bị bỏ trống, bot hỏi lại mãi.
            system += ("\nTRẠNG THÁI: bot ĐÃ gửi bản tin nháp của căn đang nói. Các tin bot gửi sau đó (nhắc xem bản tin, hỏi xác "
                       "nhận đã ổn chưa, hỏi phí) vẫn là đang chờ khách duyệt CHÍNH bản nháp này.\n")
        if conv.prop.fields.get("dia_chi"):
            system += f"\nĐỊA CHỈ ĐANG GHI của căn đang nói tới: {conv.prop.fields['dia_chi']}\n"
        system += self._khoi_du_an_da_hoi(conv)   # SRS-5.1zzzzzzz181: khách xác nhận dự án kho gợi ý → AI ghi du_an
        system += khoi_tin_tra_loi(conv.tin_tra_loi)   # SRS-5.1zzzzzzz270: khách bấm "Trả lời" một tin
        # Phía mua (SRS-5.1zzzzzzz70): khách mua thấy căn đang có (AI chỉ đúng mã); người rao thấy câu khách đang hỏi họ.
        kho = self._convstore
        conv.can_mua, conv.cau_hoi_cho = [], []
        if conv.role == "buyer" and getattr(kho, "can_phu_hop", None) is not None:
            with _do(conv, "kho_doc"):
                conv.can_mua = self._can_goi_y(conv)
            system += (khoi_can_lap_viec(conv.can_mua) + KHOI_VAI_MUA_LAP_VIEC   # SRS-5.1zzzzzzz294: không dặn cách nói ở lượt đọc ý
                       + khoi_nhu_cau(conv.buyer_lead, conv.nhu_cau_khac))
            if getattr(kho, "lich_xem_cua", None) is not None:   # SRS-5.1zzzzzzz560: AI thấy giờ đang ghi mới ghi được giờ đầy đủ khi khách đổi
                system += khoi_lich_lap_viec(kho.lich_xem_cua(conv.user_key))
        if getattr(kho, "cau_hoi_cho_nguoi_ban", None) is not None:   # mọi vai: chủ nhà đang tìm mua vẫn trả lời câu hỏi về căn mình (SRS-560)
            with _do(conv, "kho_doc"):
                conv.cau_hoi_cho = kho.cau_hoi_cho_nguoi_ban(conv.user_key)
            system += khoi_cau_hoi_cho(conv.cau_hoi_cho, conv.role == "buyer")
        if conv.role != "buyer":
            # SRS-5.1zzzzzzz476 (LQC đợt 1): giờ hiện tại để AI quy "chiều nay", "mai" ra giờ hẹn; lời hẹn còn treo để AI biết chủ đã làm xong chưa.
            from .lqc import hen_dang_treo
            from .prompts import khoi_bay_gio
            h = hen_dang_treo(conv)
            system += khoi_bay_gio(time.time(), h.prop.fields.get("_hen_viec") if h else None, float(h.prop.fields["_hen_luc"]) if h else None)
        conv.loi_khach_luot = " ".join(m.content for m in src if m.role == "user" and not m.content.startswith(DAU_TA_ANH_CHUP))
        plan = None
        if gop and ban_gon:
            # SRS-5.1zzzzzzz371: MỘT vòng agent Sonnet cho cả đọc ý / ghi và viết lời — bước 1 ở đây (công cụ ghi qua cổng code), bước 2 ở chỗ
            # viết lời. Đường duy nhất của người bán (công tắc gỡ, chủ dự án 03/11); vòng hỏng → form JSON (Haiku) dưới làm dự phòng.
            with _do(conv, "lap_thao_tac"):
                plan = agent_gop.mo(self, conv, system.split(RANH_GIOI_CACHE, 1)[1])
        elif gop and gon:
            # SRS-5.1zzzzzzz380 (chủ dự án 03/11 duyệt "Phía mua đi cùng kiểu vòng gộp như phía bán — một đường cho cả hai phía, sửa luật một
            # chỗ"): khách mua cũng MỘT vòng agent — bước 1 ở đây (ô nhu cầu / việc căn / ý khách qua công cụ ghi), bước 2 ở chỗ viết lời mua.
            with _do(conv, "lap_thao_tac"):
                plan = agent_gop.mo_mua(self, conv, system.split(RANH_GIOI_CACHE, 1)[1])
        if plan is None:
            with _do(conv, "lap_thao_tac"):
                plan = self._provider.extract(system, src, operations_schema_mua() if gon else operations_schema_ban() if ban_gon else operations_schema())
        if (gon and plan.get("user_intent") == "sell") or (ban_gon and PHIA_MUA_BAT and plan.get("user_intent") == "buy"):
            # Form / vòng của một phía không có ô của phía kia (SRS-5.1zzzzzzz293, 303) → đọc lại bằng phía kia. Phía mua tắt thì vai không thành
            # buyer, khỏi đọc lại (SRS-5.1zzzzzzz554).
            sang = "bán" if gon else "mua"
            lai = None
            if gop:   # SRS-5.1zzzzzzz566: đi vòng công cụ phía kia (có cache, có bước 2) thay form đầy đủ ~68 nghìn chữ
                with _do(conv, "lap_thao_tac"):
                    lai = (agent_gop.mo if gon else agent_gop.mo_mua)(self, conv, system.split(RANH_GIOI_CACHE, 1)[1])
            if lai is not None and lai.get("user_intent") != ("buy" if gon else "sell"):
                log.warning("Kế hoạch: đọc ra ý %s — đọc lại bằng vòng phía %s", sang, sang)
                # Người đang rao căn mà hỏi mua: thao tác rổ hàng của vòng bán giữ nguyên; khách mới thì vòng bán chỉ có nhu cầu mua ghi nhầm ô tin.
                viec = lai["operations"] if gon else (plan.get("operations") or []) if conv.role == "seller" else []
                plan = {**plan, **lai, "user_intent": "sell" if gon else "buy", "operations": viec}
            else:
                log.warning("Kế hoạch: đọc ra ý %s — đọc lại bằng form đầy đủ", sang)
                conv.vong_mua = conv.vong_gop = None   # viết lời đi đường không vòng
                system = OPERATIONS_SYSTEM + system[len(form):]
                with _do(conv, "lap_thao_tac"):
                    plan = self._provider.extract(system, src, operations_schema())
        if isinstance(plan.get("operations"), str):
            # SRS-5.1zzzzzzz78: Haiku có lượt trả `operations` thành chuỗi mà giải dễ dãi cũng hỏng — gọi lại một lần thay vì mất
            # mọi ô của lượt (lượt cuối hội thoại thì mất hẳn).
            log.warning("Kế hoạch: operations là chuỗi không giải được — gọi lại lượt lập thao tác một lần")
            with _do(conv, "lap_thao_tac"):
                plan = self._provider.extract(system, src, operations_schema())
        # SRS-5.1zzzzzzz78: Haiku hay đặt `bang_chung` LỌT VÀO TRONG `fields` (log bắn thử) — kéo ra cấp thao tác, không thì cụm trích
        # không được dùng và "bang_chung" thành một ô lạ.
        # SRS-5.1zzzzzzz86: cùng hình lỗi với MỌI khoá cấp kế hoạch — bắn thử KB1 lần 2, Haiku đặt `ngoai_vung` vào `fields` của thao tác,
        # cờ vùng không bật và "ngoai_vung" thành một ô tin. Kéo hết khoá cấp kế hoạch (theo schema, không liệt kê tay) ra ngoài.
        cap_ke_hoach = set((operations_schema().get("properties") or {})) - {"operations"}
        for o in plan.get("operations") or []:
            f = o.get("fields") if isinstance(o, dict) else None
            if isinstance(f, dict):
                for k in cap_ke_hoach & set(f):
                    v = f.pop(k)
                    if v not in (None, "", [], {}) and plan.get(k) in (None, "", [], {}):
                        plan[k] = v
            if isinstance(f, dict) and "bang_chung" in f:
                bc = f.pop("bang_chung")
                if isinstance(bc, str):
                    try:
                        bc = json.loads(bc)
                    except ValueError:
                        bc = None
                if isinstance(bc, dict):
                    o["bang_chung"] = {**bc, **(o.get("bang_chung") if isinstance(o.get("bang_chung"), dict) else {})}
        # SRS-5.1zzzzzzz77: bắn thử thấy ô khách vừa nói (vd "diện tích sàn tầm 170m vuông") có lượt không vào kế hoạch mà không dòng
        # "Bỏ ô" nào — ghi TÊN ô lượt AI trả (không giá trị: log có thể chứa dữ liệu khách) để biết hụt ở AI hay ở code.
        # Model có lúc trả thao tác không phải object (chuỗi) — chỗ áp dụng bỏ qua chúng (`isinstance(op, dict)`), log cũng vậy; bản đầu
        # của dòng log này gọi .get trên chuỗi → 500 cả lượt chat (bắn thử 19/10 10:49).
        # warning chứ không info: lõi chạy dưới uvicorn chỉ in từ mức warning (bắn thử 19/10: dòng info không hiện trong journal).
        # Tin phụ chế độ test (SRS-5.1zzzzzzz130): kể ô AI đề xuất CÓ giá trị; khoá AI trả rỗng / null tách riêng — chúng không qua cổng bằng
        # chứng nên không có dòng "Bỏ ô" nào (bắn thử 22/10: Gemini trả gan_nga_tu / unit_type = null, tin phụ cũ kể như AI đề xuất thật).
        log.warning("Kế hoạch: %s", [(o.get("op"), sorted(o["fields"].keys()) if isinstance(o.get("fields"), dict) else type(o.get("fields")).__name__)
                                   if isinstance(o, dict) else type(o).__name__ for o in plan.get("operations") or []])

        # Sticky conversation attributes (never downgrade role to unknown).
        raw_role = plan.get("seller_role")
        # SRS-5.1zzzzzzz213 (khách ảo 26/10: anh K. môi giới 8 năm bị báo phí 1 % — model đoán vai "chủ nhà" từ "a cần đăng tin"): vai chỉ nhận khi
        # cụm trích GỌI TÊN vai và nằm trong lời khách gần đây (bất biến phí, CLAUDE.md "chỉ thành tu_nhan khi cụm trích GỌI TÊN vai"); chưa
        # có bằng chứng thì giữ UNKNOWN → câu phí nêu cả hai mức.
        vua_thanh_cdt = False
        gan_khach = [t.content for t in conv.history if t.role == "user" and t.content][-6:]
        if raw_role in {r.value for r in SellerRole if r is not SellerRole.UNKNOWN} and _vai_co_bang_chung(
                plan.get("seller_role_trich_dan"), gan_khach):
            vua_thanh_cdt = raw_role == SellerRole.CHU_DAU_TU.value and conv.user_type is not SellerRole.CHU_DAU_TU
            conv.user_type = SellerRole(raw_role)
        elif (raw_role == "nguoi_nha_nho_ban" and conv.user_type is SellerRole.CHU_NHA
              and _vai_co_bang_chung(plan.get("seller_role_trich_dan"), gan_khach)):
            # SRS-5.1zzzzzzz320: người nhà đăng giùm không phải chính chủ — không giữ vai chủ nhà (bản tin không được ghi "Chính chủ"). Phí:
            # về UNKNOWN như khách chưa nói vai (câu phí nêu cả hai mức), không tự gán mức mới.
            conv.user_type = SellerRole.UNKNOWN
        # SRS-5.1zzzzzzz544 (audit ECC chat Zalo P0-3): mã sự thật (giấy tờ / hoàn công / đường vào…) ở cấp kế hoạch, không theo từng căn — ghi
        # NGAY vào căn đang nói thì "căn 2 hẻm xe hơi, sổ hồng riêng" đè lên căn cũ đang hiện web. Kế hoạch có thao tác đổi căn (mở căn mới / nhắm
        # căn khác) → hoãn tới `_ap_dung_ke_hoach`, ghi vào căn của thao tác sau khi áp.
        if _ke_hoach_doi_can(plan):
            plan[_SU_THAT_CHO] = (gan_khach, conv.active.listing_id)
        else:
            _ghi_su_that_can(conv, plan, gan_khach)
        if conv.role != "buyer":
            from .lqc import ghi_tu_ke_hoach
            ghi_tu_ke_hoach(conv, plan, gan_khach, time.time())   # SRS-5.1zzzzzzz476: hẹn / bận / không có / thôi hỏi

        intent = plan.get("user_intent")
        if _MA_KICH_HOAT.search(conv.loi_khach_luot or "") and getattr(self._convstore, "noi_moi_gioi", None) is not None:
            # SRS-5.1zzzzzzz524 (ban thu 17/11: cuoc chat dang o vai mua thi luot nhan ma di nhanh mua, khong ai bao ket qua kich hoat):
            # luot co ma kich hoat moi gioi la viec cua phia ban.
            intent = "sell"
            plan.pop("buyer_lead", None)
        has_seller_context = (
            conv.role == "seller"
            or any(k != "_loc_khach" for k in conv.prop.fields)   # dau loc khach (SRS-521) khong phai thong tin can
            or bool(conv.prop.loai_hinh)
            or any(not self._is_stub_listing(li) for li in conv.listings)
        )

        # Định tuyến theo ngữ nghĩa thực tế (Semantic Intent do Gemini hiểu toàn câu).
        # SRS-5.1zzzzzzz153 (chủ dự án 23/10/2026: khách vừa mua vừa bán vài căn): MỘT Zalo là một khách, vai theo Ý ĐỊNH CỦA LƯỢT NÀY chứ
        # không bị dính vào phía bán mãi. Bản trước chỉ cho sang vai mua khi khách HOÀN TOÀN không có dấu vết bán — chị N. (tester) từng thử vai
        # bán nên mọi lượt sau, kể cả lúc hẹn xem nhà, đều chạy nhánh bán: lịch hẹn / số điện thoại không được ghi, bot vẫn nói "em chuyển
        # chủ nhà rồi", và tin nhắc xin ảnh của người bán gửi nhầm cho người đang đi xem nhà. Nay: ý định "buy" sang vai mua (trừ lúc đang
        # chờ khách duyệt bản nháp / xác nhận ẩn tin — câu nói đó thuộc việc bán), "sell" sang vai bán, lượt mơ hồ ở lại vai mua nếu đang
        # ở đó. Tin / rổ hàng của phía bán và hồ sơ nhu cầu phía mua đều giữ nguyên, chỉ vai của lượt đổi.
        # SRS-5.1zzzzzzz560: `listing_proposed` còn bật sau khi tin đã đăng — dùng nó thì chủ nhà có tin không bao giờ vào được vai mua.
        dang_giua_viec_ban = bool(cho_duyet_ban_nhap(conv) or conv.pending_destructive)
        if intent not in ("buy", "sell") and not has_seller_context and conv.role != "buyer" and self._go_ma_can_dang_hien(conv):
            # SRS-5.1zzzzzzz273 (bắn thử ban-thu-kiem H 29/10): khách mới nhắn số ký gửi "căn #SEED0040 trần cao bao nhiêu" — model lúc ra
            # "buy", lúc không; không ra thì lượt đi nhánh bán ("nhà phố hay chung cư?"), câu hỏi không tới ai. Lưới đỡ bằng DỮ LIỆU: mã tin
            # khách gõ là một căn đang hiện trên hệ thống (khách chưa có việc bán nào) → khách đang hỏi căn để mua / thuê.
            intent = "buy"
        so_luot = SO_TU_VAN if conv.so_nhan == SO_TU_VAN else "ky_gui"
        doi_so = mo_lai = False
        chuyen_mua = False
        if not PHIA_MUA_BAT:
            # SRS-5.1zzzzzzz526: phía mua tắt — không lượt nào vào vai mua. Khách tỏ ý mua / thuê (không phải đang giữa việc bán) → lượt này
            # chuyển người phụ trách (khối `khoi_loc_khach("mua")` + `bao_can_nguoi` bên dưới); còn lại là việc của người bán như mọi lượt.
            chuyen_mua = intent == "buy" and not (has_seller_context and dang_giua_viec_ban)
            if chuyen_mua:
                plan["operations"] = []
                plan.pop("buyer_lead", None)
            if intent == "sell" or has_seller_context:
                conv.role, conv.so_vai = "seller", so_luot
        elif intent == "buy" and not (has_seller_context and dang_giua_viec_ban):
            conv.so_vai = so_luot
            conv.role = "buyer"
            if conv.buyer_lead is None:
                conv.buyer_lead = BuyerLead(user_key=conv.user_key)
            if plan.get("buyer_lead"):
                self._chon_nhu_cau(conv, plan["buyer_lead"])
                conv.buyer_lead.update({k: v for k, v in plan["buyer_lead"].items() if k not in ("nhu_cau_moi", "nhu_cau_thoi")})
        elif intent == "sell":
            conv.so_vai = so_luot
            conv.role = "seller"
        elif conv.so_vai is not None and conv.so_vai != so_luot:
            # SRS-5.1zzzzzzz331 (ca thật 02/11: tìm mua ở số tư vấn rồi "chào em" ở số ký gửi → bot hỏi "khu vực tìm mua"): lượt mơ hồ ở số KHÁC
            # số đã đặt vai → vai mặc định của số đang nhắn. Nhu cầu mua / tin rao của số kia giữ nguyên, chỉ không quyết vai.
            conv.role = "buyer" if so_luot == SO_TU_VAN else "seller"
            if conv.role == "buyer" and conv.buyer_lead is None:
                conv.buyer_lead = BuyerLead(user_key=conv.user_key)
            conv.so_vai, doi_so = so_luot, True
        elif _mua_cu_mo_lai(conv):
            # SRS-5.1zzzzzzz461: lượt mơ hồ (lời chào) mở lại cuộc chat ở số ký gửi → việc của số đang nhắn, như đổi số (SRS-331). Nhu cầu mua
            # giữ nguyên; khách nói tìm mua thì nhánh "buy" ở trên đã đưa về vai mua.
            conv.role = "seller" if has_seller_context else "unknown"
            mo_lai = True   # lượt viết lời chào theo số ký gửi, như đổi số
        elif conv.role == "buyer" and conv.buyer_lead is not None:
            pass   # lượt mơ hồ ("ok", "xem được không") của người đang nói chuyện mua: ở lại nhánh mua
        elif has_seller_context:
            conv.role = "seller"
        elif conv.so_nhan == SO_TU_VAN:
            # SRS-5.1zzzzzzz210: số tư vấn — lượt mơ hồ (lời chào, "alo") chưa có việc bán nào thì vào vai MUA; khách nói bán thì nhánh "sell"
            # ở trên đã đưa sang vai bán (nhắn nhầm số vẫn được trả lời).
            conv.role = "buyer"
            if conv.buyer_lead is None:
                conv.buyer_lead = BuyerLead(user_key=conv.user_key)
        if conv.so_vai is None and conv.role in ("buyer", "seller"):
            conv.so_vai = so_luot   # vai đặt (hay giữ) trên số này
        if conv.role != "buyer":
            conv.vong_mua = None   # SRS-5.1zzzzzzz380: vai lượt này không còn là mua (vd đổi số Zalo) — bước 2 mua không chạy

        conv.duyet_luot = None   # quyết ở `_quyet_duyet` (một nơi, Đợt 4) sau khi đọc xong xin_dang / yeu_cau_viet
        conv.duyet_can_id = ""
        y = plan.get("duyet_ban_nhap")
        cuoi = next((t.content for t in reversed(conv.history) if t.role == "user"), "")
        # SRS-5.1zzzzzzz177 (chat thử 24/10: cư dân hỏi "đồng hồ nước… cắt ngày nào" bị ép vào luồng rao bán, có cả dòng `listings`): khách hỏi việc
        # ngoài nhà đất khi CHƯA tỏ ý bán / mua → không ghi ô (operations rỗng), không tạo tin, đếm lượt để lần hai đề nghị nối người.
        nv = plan.get("hoi_ngoai_viec")
        la_ngoai_viec = False
        # Q5 (chủ dự án 02/11/2026, SRS-5.1zzzzzzz328): việc bot tự giao — nhận theo ý AI đọc, không đòi cụm nguyên văn (SRS-281).
        if isinstance(nv, str) and nv.strip() and intent not in ("buy", "sell") and not has_seller_context:
            conv.so_luot_ngoai_viec += 1
            la_ngoai_viec = True   # ghi vào y_luot SAU chỗ làm mới y_luot bên dưới
            plan["operations"] = []
            plan.pop("buyer_lead", None)
        # SRS-5.1zzzzzzz521 (bản anh Luận, FDA nhận diện 10): tin rác / hỏi dạo — AI đọc theo nghĩa, cụm trích phải có trong lời khách, và chỉ
        # khi khách chưa tỏ ý bán / mua, chưa khai căn nào. Dấu `_loc_khach` nằm trên mọi căn của hội thoại (kể cả căn mồi rỗng) để vòng nền
        # không chạy theo (`lqc.chu_dang_hen`). Lượt nào khách tỏ ý bán / mua thì gỡ dấu.
        # SRS-5.1zzzzzzz524 (chủ dự án 17/11: "nối ba thứ thành một"): môi giới đã được duyệt nhắn mã kích hoạt → hệ thống nối đăng ký với
        # Zalo này ngay (rpc `noi_moi_gioi`), lượt này không ghi ô, bot chỉ báo kết quả (`prompts.khoi_kich_hoat_mg`).
        kich_hoat = None
        m_kh = _MA_KICH_HOAT.search(conv.loi_khach_luot or "")
        noi_mg = getattr(self._convstore, "noi_moi_gioi", None)
        if m_kh and noi_mg is not None:
            kich_hoat = noi_mg(m_kh.group(0).upper(), conv.user_key) or {"ok": False, "loi": "he_thong"}
            plan["operations"] = []
            plan.pop("buyer_lead", None)
            if kich_hoat.get("ok"):
                conv.user_type = SellerRole.MOI_GIOI
            log.warning("Kích hoạt môi giới: %s", "xong " + str(kich_hoat.get("ma_moi_gioi")) if kich_hoat.get("ok") else "không nối (" + str(kich_hoat.get("loi")) + ")")
        # SRS-5.1zzzzzzz527: khách do môi giới giới thiệu — lời khách có mã khách (KH-…) hoặc số điện thoại khớp một hồ sơ đang mở → hệ thống
        # ghi Zalo này vào hồ sơ (rpc `noi_khach_gioi_thieu`) để tin báo admin nói rõ môi giới nào gửi. Nhắn mã là khách tới để mua / thuê:
        # lượt này chuyển người phụ trách như mọi khách mua. Mã không gạch mà không khớp thì coi như chữ thường, bỏ qua.
        khach_gt = gt_moi = None
        noi_kgt = getattr(self._convstore, "noi_khach_gioi_thieu", None)
        if kich_hoat is None and not PHIA_MUA_BAT and noi_kgt is not None:
            m_k = _MA_KHACH.search(conv.loi_khach_luot or "")
            sdt_k = None if m_k else tim_sdt(conv.loi_khach_luot or "")
            if m_k or sdt_k:
                kq_k = noi_kgt(conv.user_key, m_k.group(0).upper() if m_k else None, sdt_k) or {}
                if kq_k.get("ok"):
                    khach_gt = kq_k
                    gt_moi = kq_k if kq_k.get("moi") else None
                elif m_k and "-" in m_k.group(0) and kq_k.get("loi") in ("khong_khop", "da_noi"):
                    khach_gt = {"ok": False, "loi": kq_k.get("loi")}
                if khach_gt is not None and (m_k or not has_seller_context):
                    chuyen_mua = True
                    plan["operations"] = []
                    plan.pop("buyer_lead", None)
                log.warning("Khách giới thiệu: %s", "đã nối " + str(kq_k.get("ma_khach")) if kq_k.get("ok") else "không nối (" + str(kq_k.get("loi")) + ")")
        loc = plan.get("loc_khach")
        la_loc = (kich_hoat is None and loc in LOC_KHACH and intent not in ("buy", "sell") and not has_seller_context
                  and _vai_co_bang_chung(plan.get("loc_khach_trich_dan"), gan_khach))
        # SRS-5.1zzzzzzz526: khách cần mua / thuê khi phía mua tắt — cùng cơ chế lọc: dấu "mua" (khi khách chưa có việc bán nào) để các lượt
        # sau không hỏi thông tin căn và vòng nền không nhắn; báo người phụ trách MỘT lần mỗi hội thoại (`_da_bao_mua`).
        mua_cu = (not PHIA_MUA_BAT and kich_hoat is None and intent != "sell" and not has_seller_context
                  and any(x.prop.fields.get("_loc_khach") == "mua" for x in conv.listings))
        la_mua = kich_hoat is None and (chuyen_mua or mua_cu)
        bao_mua_ok = True
        if la_mua:
            la_loc, loc = True, "mua"
            if not has_seller_context:
                for x in conv.listings:
                    x.prop.fields["_loc_khach"] = "mua"
            da_bao_mua = bao_mua_ok = any(x.prop.fields.get("_da_bao_mua") for x in conv.listings)
            # Báo một lần; hồ sơ giới thiệu vừa nối thì báo thêm một tin có tên môi giới. SRS-5.1zzzzzzz553 (audit 25/11 P2): lần báo trước hụt
            # thì lượt mua kế báo lại (cả lượt khách nói tiếp không mang ý mua), và lời đáp chỉ nói "đã chuyển" khi đã báo được (`bao_mua_ok`).
            if not da_bao_mua or (chuyen_mua and gt_moi is not None):
                bao = getattr(self._convstore, "bao_can_nguoi", None)
                try:
                    gt_bao = khach_gt if (khach_gt or {}).get("ok") else None
                    if gt_bao is None and noi_kgt is not None:   # không mã, không số ở lượt này: Zalo này đã nối hồ sơ nào từ trước chưa
                        gt_bao = noi_kgt(conv.user_key, None, None)
                    gt_moi = None
                    if bao is not None and bao(conv.user_key, "Khách cần mua / thuê: " + (conv.loi_khach_luot or "")[:140], None, "buyer",
                                               _them_khach_gt(gt_bao)):
                        for x in conv.listings:
                            x.prop.fields["_da_bao_mua"] = "1"
                        bao_mua_ok = True
                except Exception as e:  # noqa: BLE001 — báo hụt thì lượt vẫn đáp khách, lượt sau báo lại
                    log.warning("Báo người phụ trách (khách mua) lỗi: %s", type(e).__name__)
            log.warning("Khách cần mua / thuê: chuyển người phụ trách")
        elif la_loc:
            plan["operations"] = []
            plan.pop("buyer_lead", None)
            for x in conv.listings:
                x.prop.fields["_loc_khach"] = loc
            log.warning("Lọc khách: %s", loc)
        elif intent == "sell" or (PHIA_MUA_BAT and intent == "buy"):
            for x in conv.listings:
                x.prop.fields.pop("_loc_khach", None)
        if gt_moi is not None:   # SRS-5.1zzzzzzz527: người đang ký gửi để lại số trùng một khách môi giới gửi — lượt vẫn là việc bán, chỉ báo admin
            bao = getattr(self._convstore, "bao_can_nguoi", None)
            try:
                if bao is not None:
                    bao(conv.user_key, "Người đang ký gửi trùng số với một khách môi giới gửi", None, "seller", _them_khach_gt(gt_moi))
            except Exception as e:  # noqa: BLE001
                log.warning("Báo người phụ trách (khách giới thiệu) lỗi: %s", type(e).__name__)
        # Hỏi về gì / tự xưng gì (SRS-5.1zzzzzzz54): "hỏi về" theo ý AI đọc (SRS-5.1zzzzzzz281); xưng hô nhận khi cụm trích có thật trong một
        # trong sáu lượt khách gần nhất (xưng hô giữ qua các lượt).
        conv.hoi_ve_luot = None
        h = plan.get("hoi_ve")
        if h in ("phi", "uy_tin", "link_web", "tinh_hinh_ban", "kha_nang_ban", "dinh_gia", "diem_tin"):   # SRS-5.1zzzzzzz281: tra khối dữ kiện theo ý AI đọc, không so nguyên văn
            conv.hoi_ve_luot = h
        # SRS-5.1zzzzzzz245 (chat thử 28/10 "chú bán nhà ở 125 Bình Long…": log không có dòng "Xưng hô" nào, bot gọi "Anh" theo giới tính Zalo):
        # công cụ không ép enum nên AI có thể trả chữ ("chú", "cháu") thay mã — trước đây rơi im lặng. Chuẩn hoá ĐẦU RA AI (không đọc lời khách).
        x_tho = plan.get("xung_ho")
        x = _MA_XUNG_HO.get(bo_dau(str(x_tho or "")).strip().lower().replace(" ", "_"))
        if x_tho and not x:
            log.warning("Xưng hô: AI trả giá trị ngoài danh sách %r", str(x_tho)[:20])
        if x in ("em", "anh", "chi", "chau", "chu_co_bac"):
            gan = [t.content for t in conv.history[-12:] if t.role == "user" and t.content][-6:]
            trich = plan.get("xung_ho_trich_dan")
            # SRS-5.1zzzzzzz91 (bắn thử KB2 20/10: "mình… em" rồi lượt sau "anh/chị"): cụm trích phải CHỨA chữ xưng đó (không chỉ có
            # thật trong lời khách), và ĐỔI cách xưng đã chốt thì cụm phải ở tin vừa nhắn — cụm cũ không lật được cách xưng.
            # SRS-5.1zzzzzzz212 (bắn thử 5 khách: "e tìm thuê", "a là MG", "sao hoi nhieu vay con" đều bị gọi "anh/chị"): khách Zalo gõ tắt e / a / c,
            # và người lớn tuổi không tự xưng mà GỌI bot là con / cháu — bản trước chỉ nhận chữ tự xưng đủ.
            # SRS-5.1zzzzzzz214: khách TỰ XƯNG "cháu" / "con" ("cháu muốn bán nhà") → bot xưng cô / chú theo tên trợ lý.
            chu = {"em": ("em", "e"), "anh": ("anh", "a"), "chi": ("chi", "c"), "chau": ("chau", "con"),
                   "chu_co_bac": ("chu", "co", "bac", "di", "cau", "thim", "ong", "ba", "con", "chau")}[x]
            # Chữ tắt một ký tự so trên chữ CÒN dấu: "ạ" bỏ dấu thành "a", "ê" thành "e" — so trên chữ bỏ dấu thì "dạ em gửi ạ" cũng thành "anh".
            hop = bool({c for c in chu if len(c) > 1} & set(re.findall(r"[a-z]+", bo_dau(str(trich or "")).lower()))
                       or {c for c in chu if len(c) == 1} & set(re.findall(r"\w+", str(trich or "").lower())))
            cu = (conv.xung_ho or "").partition(":")[0]
            nguon = [cuoi] if (cu and cu != x) else gan
            if hop and any(_trich_dan_khop(trich, c) for c in nguon):
                # SRS-5.1zzzzzzz233 (chat chị Ngân 28/10: khách "chú bán nhà…", tin nhắc 5 phút mở "Anh ơi…"): nhóm "chu_co_bac" mất chữ khách
                # xưng nên câu mẫu không gọi đúng được — giữ kèm chữ đó ("chu_co_bac:chú"); chữ cũ còn nếu lần này không thấy chữ nào.
                lon = _chu_lon_tuoi(trich) if x == "chu_co_bac" else None
                giu = (conv.xung_ho or "").partition(":")[2] if cu == x else ""
                conv.xung_ho = f"{x}:{lon or giu}" if x == "chu_co_bac" and (lon or giu) else x
            log.warning("Xưng hô: AI=%s · nhận=%s · đang=%s", x, hop and any(_trich_dan_khop(trich, c) for c in nguon), conv.xung_ho)

        # SRS-5.1zzzzzzz212 (bắn thử 5 khách, cô T.: hệ thống chọn hỏi giá, model hỏi phường; sổ "lờ" chỉ ghi ô hệ thống chọn nên phường
        # bị hỏi lần 2, lần 3 như mới): ô mà lời bot lượt trước THẬT SỰ hỏi (AI đọc theo nghĩa) cũng tính vào cụm vừa hỏi để đếm lờ.
        bvh = plan.get("bot_vua_hoi")
        if isinstance(bvh, list):
            them = [o for o in bvh if isinstance(o, str) and o in FIELD_LABELS and o not in conv.cum_vua_hoi]
            if them:
                conv.cum_vua_hoi = list(conv.cum_vua_hoi) + them

        # Xin xem bản vẽ / hỏi dự án / tả dự án / xác nhận xoá (SRS-5.1zzzzzzz55): nhận khi cụm trích có trong tin vừa nhắn.
        conv.y_luot = {}
        if isinstance(bvh, list):   # SRS-5.1zzzzzzz438: ô lời bot lượt trước thật sự hỏi — câu khách đáp là giá trị của ô đó (`_gia_tri_ghi`)
            conv.y_luot["_bot_vua_hoi"] = [o for o in bvh if isinstance(o, str) and o in FIELD_LABELS]
        if doi_so:
            conv.y_luot["_doi_so"] = True   # SRS-5.1zzzzzzz331: lượt đầu của vai này trên số đang nhắn — chào theo số
        if mo_lai:
            conv.y_luot["_mo_lai"] = True   # SRS-5.1zzzzzzz461: khách mở lại cuộc chat ở số ký gửi — chào theo số, giữ chuyện tìm mua
        if plan.get("_chua_ro_can") or plan.get("_dich_lac"):   # SRS-5.1zzzzzzz310: agent bóc từ chối ghi vì lời khách chưa chỉ ra căn nào
            conv.y_luot["chua_ro_can"] = list(plan.get("_chua_ro_can") or plan["_dich_lac"])
        if la_ngoai_viec:
            conv.y_luot["ngoai_viec"] = conv.so_luot_ngoai_viec   # SRS-5.1zzzzzzz177
        if la_loc:
            conv.y_luot["loc_khach"] = loc   # SRS-5.1zzzzzzz521
            if loc == "mua":
                conv.y_luot["bao_mua_ok"] = bao_mua_ok   # SRS-5.1zzzzzzz553
            if loc == "mua" and khach_gt is not None:
                conv.y_luot["khach_gt"] = khach_gt   # SRS-5.1zzzzzzz527
        if kich_hoat is not None:
            conv.y_luot["kich_hoat_mg"] = kich_hoat   # SRS-5.1zzzzzzz524
        for k in ("xin_xem_ban_ve", "cau_hoi_du_an", "mo_ta_du_an"):   # Q5 (SRS-5.1zzzzzzz328): theo ý AI đọc, không so nguyên văn
            if _ai_co_y(plan.get(k)):
                conv.y_luot[k] = True
        if conv.y_luot.get("xin_xem_ban_ve") and plan.get("ban_do_du_an") is True:
            conv.y_luot["ban_do_du_an"] = True
        # Xin gặp người thật (SRS-5.1zzzzzzz82). SRS-5.1zzzzzzz281: AI đọc theo ý khách ("cho anh nói chuyện với ai đó", "gọi anh nhé") — nhận
        # luôn; bản trước đòi cụm nguyên văn nên lời AI tóm lại bị bỏ, bot không báo admin.
        if isinstance(plan.get("can_nguoi_that"), str) and plan["can_nguoi_that"].strip():
            conv.y_luot["can_nguoi_that"] = str(plan["can_nguoi_that"]).strip()
        # SRS-5.1zzzzzzz240 (chủ dự án 28/10, OPEN-21 a): người rao vừa tự nhận là chủ đầu tư → không báo con số phí, báo admin MỘT lần (lượt vai
        # đổi sang CĐT) để bộ phận hợp tác dự án liên hệ — lời "em đã báo" nhờ vậy là thật.
        if vua_thanh_cdt:
            conv.y_luot["cdt_bao_admin"] = True
            conv.y_luot.setdefault("can_nguoi_that", "Người rao tự nhận là CHỦ ĐẦU TƯ — phí theo thoả thuận riêng, nhờ admin / bộ phận hợp tác dự án liên hệ")
        # Hỏi pháp lý / thủ tục (SRS-5.1zzzzzzz176): khoá phải có trong kho (hoặc "khac"); không so nguyên văn (SRS-5.1zzzzzzz281). Nhạy cảm
        # → báo admin cùng đường khách xin gặp người thật (server đọc `can_nguoi_that`).
        hp = plan.get("hoi_phap_ly")
        if isinstance(hp, str) and (hp in phap_ly.KHOA or hp == phap_ly.KHAC):   # SRS-5.1zzzzzzz281: khoá theo ý AI đọc, không so nguyên văn
            conv.y_luot["hoi_phap_ly"] = hp
            if plan.get("phap_ly_nhay_cam") is True:
                conv.y_luot["phap_ly_nhay_cam"] = True
                conv.y_luot["can_nguoi_that"] = str(plan.get("phap_ly_trich_dan") or "").strip() or cuoi.strip()
            elif self._dia_danh is not None:
                # SRS-5.1zzzzzzz231: nguyên văn điều luật gần nghĩa câu khách (kho dieu_luat) — kèm câu soạn sẵn, hoặc thay "chưa có" khi ngoài kho.
                conv.y_luot["dieu_luat"] = self._dia_danh.dieu_luat(cuoi)
        if h or hp:   # SRS-5.1zzzzzzz233: bắn thử 176 trượt mà log không cho biết AI đọc "phí" hay "pháp lý" — in khoá + kết quả kiểm trích
            log.warning("Hỏi về: hoi_ve=%s nhận=%s · hoi_phap_ly=%s nhận=%s%s", h, conv.hoi_ve_luot is not None, hp, "hoi_phap_ly" in conv.y_luot,
                     f" (trích pháp lý: {str(plan.get('phap_ly_trich_dan') or '')[:80]!r})" if _la_id_thu(conv.user_key) else "")
        # Thả tim (SRS-5.1zzzzzzz163): lời chào / lời đáp ngắn đồng ý do AI đọc theo nghĩa (cụm trích có trong tin vừa nhắn), hoặc khách vừa
        # duyệt bản nháp. Không dò từ khoá ở code.
        if plan.get("loi_xa_giao") in ("chao", "dong_y") and _trich_dan_khop(plan.get("loi_xa_giao_trich_dan"), cuoi):
            conv.y_luot["tha_tim"] = str(plan["loi_xa_giao"])
        # Khách chấm sao cho AI (SRS-5.1zzzzzzz104): AI đọc số sao theo nghĩa; nhận khi lời bot NGAY TRƯỚC là câu xin chấm sao (code
        # sinh, so chuỗi tất định) và cụm trích có trong tin vừa nhắn. Khách mua báo đã đủ thông tin căn: cụm trích trong tin vừa nhắn.
        bot_truoc = next((t.content for t in reversed(conv.history) if t.role == "assistant"), "")
        sao = doc_sao(plan.get("danh_gia_sao"))
        if sao and vua_xin_sao(bot_truoc) and _trich_dan_khop(plan.get("danh_gia_trich_dan"), cuoi):
            conv.y_luot["danh_gia"] = (sao, str(plan["danh_gia_trich_dan"]).strip())
        if _ai_co_y(plan.get("xong_viec_mua")):   # Q5 (SRS-5.1zzzzzzz328)
            conv.y_luot["xong_viec_mua"] = True
        # Căn nằm ngoài vùng nhận tin (SRS-5.1zzzzzzz86): AI đọc tỉnh / thành, code kiểm cụm địa danh có trong một trong sáu lượt
        # khách gần nhất (tỉnh có thể đã nói ở lượt trước). Cờ gắn lên căn SAU khi áp thao tác (căn mới có thể vừa được tạo).
        # Khách bảo đăng tin (SRS-5.1zzzzzzz86): AI đọc theo nghĩa, code kiểm cụm trích có trong tin vừa nhắn.
        if _trich_dan_khop(plan.get("xin_dang"), cuoi):
            conv.y_luot["xin_dang"] = str(plan["xin_dang"]).strip()
        if _trich_dan_khop(plan.get("xin_xem_tin"), cuoi):
            conv.y_luot["xin_xem_tin"] = str(plan["xin_xem_tin"]).strip()
        # SRS-5.1zzzzzzz218: khách dặn CÁCH VIẾT bản tin — AI đọc theo nghĩa, code giữ cụm nằm nguyên trong tin vừa nhắn.
        yc = plan.get("yeu_cau_viet")
        if isinstance(yc, list):
            # Cụm nằm nguyên trong tin, HOẶC mọi chữ của cụm đều có trong tin (AI hay rút gọn / đảo chữ: "đem lên tiêu đề nhấn mạnh"
            # từ "em lại đem lên trên tiêu đề nhấn mạnh") — bắn thử 27/10 (run 40447321762) sổ chỉ giữ 2/4 lời dặn.
            # và so không khoảng trắng: khách gõ "5 m", AI trích "5m" (run 40449155997 bỏ mất "mặt tiền 5 m xứng đáng để nói").
            lien = lambda t: re.sub(r"[^0-9a-z]", "", bo_dau(str(t or "")).lower())
            giu = [str(x).strip() for x in yc if isinstance(x, str) and x.strip()
                   and (_trich_dan_khop(x, cuoi) or _chu_co_trong_loi_khach(x, [cuoi]) or (lien(x) and lien(x) in lien(cuoi)))]
            if len(giu) != len([x for x in yc if isinstance(x, str) and x.strip()]) or giu:
                log.warning("Yêu cầu viết: AI=%d giữ=%d", len([x for x in yc if isinstance(x, str) and x.strip()]), len(giu))   # chỉ số đếm
            if giu:
                conv.y_luot["yeu_cau_viet"] = list(dict.fromkeys(giu))
        conv.duyet_luot = self._quyet_duyet(conv, plan, cuoi)
        if conv.duyet_luot == "dong_y":
            conv.y_luot["tha_tim"] = "duyet"
        if conv.listing_proposed:
            # Một dòng mỗi lượt chờ duyệt (SRS-5.1zzzzzzz94): bắn thử 21/10 có hai lượt khách bảo đăng mà không thành duyệt, journal không
            # cho biết hụt ở AI (bỏ trống) hay ở code (cụm trích không khớp). Chỉ ghi tên / cờ, không ghi lời khách.
            log.warning("Duyệt: AI=%s trích_khớp=%s xin_đăng=%s → %s%s", y or "-", _trich_dan_khop(plan.get("duyet_trich_dan"), cuoi),
                        "xem" if conv.y_luot.get("xin_xem_tin") else bool(conv.y_luot.get("xin_dang")), conv.duyet_luot or "-",
                        # SRS-5.1zzzzzzz247: cụm trích chỉ in với ID thử (CLAUDE.md §5) — để biết AI trích gì khi không khớp
                        f" (trích: {str(plan.get('duyet_trich_dan') or '')[:80]!r})" if _la_id_thu(conv.user_key) else "")
        if conv.duyet_luot == "dong_y":
            moc = _tin_khach_sau_ban_nhap(conv)[0]
            if moc is not None:
                conv.prop.fields["_duyet_ban"] = moc   # SRS-5.1zzzzzzz247: bản nháp này đã duyệt
        if conv.duyet_luot:
            conv.duyet_can_id = conv.active.listing_id   # SRS-5.1zzzzzzz544 (P0-2): chốt căn được duyệt trước khi thao tác đổi căn đang nói
        # SRS-5.1zzzzzzz241 (chủ dự án 28/10, OPEN-59 a): khách muốn CÙNG căn vừa bán vừa cho thuê → mở thêm tin loại kia (hai tin, hai giá).
        # SRS-5.1zzzzzzz544 (audit ECC chat Zalo P0-2): tách SAU bước quyết duyệt — tách đổi căn đang nói sang tin mới (chưa có bản nháp), bản
        # trước chạy trước `_quyet_duyet` nên lời duyệt của căn gốc mất.
        if plan.get("ca_ban_ca_thue") is True and _trich_dan_khop(plan.get("ca_ban_ca_thue_trich_dan"), cuoi):
            loai = self._tach_tin_ban_thue(conv)
            if loai:
                conv.y_luot["tach_ban_thue"] = loai
        nv = str(plan.get("ngoai_vung") or "").strip()
        if conv.role != "buyer":
            # Một dòng mỗi lượt người bán (SRS-5.1zzzzzzz96, đo nhận vùng): chỉ cờ — không ghi tên tỉnh / lời khách.
            gan_nv = [t.content for t in conv.history[-12:] if t.role == "user" and t.content][-6:]
            log.warning("Vùng: AI=%s trích_khớp=%s trong_danh_sách=%s", bool(nv),
                        any(_trich_dan_khop(plan.get("ngoai_vung_trich_dan"), c) or _trich_dan_khop(nv, c) for c in gan_nv)
                        if nv else "-",
                        trong_vung_nhan_tin(nv) if nv else "-")
        if nv and trong_vung_nhan_tin(nv):   # SRS-5.1zzzzzzz96: AI báo "ngoài vùng" một tỉnh nằm TRONG danh sách → bỏ
            log.warning("Bỏ cờ ngoài vùng: tỉnh AI đọc nằm trong vùng nhận tin")
            nv = ""
        if nv and conv.role != "buyer":
            gan = [t.content for t in conv.history[-12:] if t.role == "user" and t.content][-6:]
            # Bằng chứng: cụm AI trích, HOẶC chính tên tỉnh AI đọc ra nằm trong lời khách (SRS-5.1zzzzzzz107) — tỉnh suy từ tên thành
            # phố ("Nha Trang" → Khánh Hòa) thì vẫn cần cụm trích.
            if any(_trich_dan_khop(plan.get("ngoai_vung_trich_dan"), c) or _trich_dan_khop(nv, c) for c in gan):
                conv.y_luot["ngoai_vung"] = nv
        if plan.get("xac_nhan_xoa") in ("dong_y", "tu_choi") and _trich_dan_khop(plan.get("xac_nhan_trich_dan"), cuoi):
            conv.y_luot["xac_nhan_xoa"] = plan["xac_nhan_xoa"]
        # Việc khách mua / người rao trả lời câu khách hỏi (SRS-5.1zzzzzzz70). SRS-5.1zzzzzzz281: việc khách mua AI đọc theo ý khách — nhận luôn.
        mua = plan.get("mua")
        if conv.role == "buyer" and isinstance(mua, dict) and mua:
            nhan = _loc_viec_mua(mua)
            if nhan:
                conv.y_luot["mua"] = nhan
                log.warning("Mua: nhận việc %s", sorted(k for k in nhan if k != "ma_can"))   # chỉ tên việc, không lời khách
        elif isinstance(mua, dict) and mua:
            log.warning("Mua: AI có đọc việc (hẹn=%s) nhưng người nhắn không ở vai mua — vai=%s", bool(mua.get("hen_xem")), conv.role)
        tl = plan.get("tra_loi_khach_hoi")
        if isinstance(tl, dict) and tl.get("id") in {c.get("id") for c in conv.cau_hoi_cho} and str(tl.get("tra_loi") or "").strip():
            # SRS-5.1zzzzzzz281: câu trả lời đi thẳng tới khách mua (thông tin về căn) — AI viết lại mà không nằm nguyên trong tin người rao thì
            # chuyển NGUYÊN lời người rao, không bỏ (bản trước bỏ im lặng: khách mua chờ mãi) và không chuyển câu AI tự diễn.
            tra = str(tl["tra_loi"]).strip() if _trich_dan_khop(tl.get("tra_loi"), cuoi) else cuoi.strip()
            conv.y_luot["tra_loi_khach_hoi"] = {"id": tl["id"], "tra_loi": tra}
        xac_nhan = getattr(self._convstore, "xac_nhan_con_ban", None)
        if plan.get("con_ban") is True and conv.role != "buyer" and xac_nhan is not None:
            # SRS-5.1zzzzzzz295: chủ nhà đáp "còn" tin hỏi 20 ngày (`hoi_con_ban`) → ghi mốc xác nhận cho các căn vừa được hỏi.
            with _do(conv, "kho_ghi"):
                if xac_nhan(conv):
                    conv.y_luot["da_xac_nhan_con_ban"] = True
        return plan

    @staticmethod
    def _ma_can_bot_vua_nhac(conv: Conversation) -> list[str]:
        """Mã căn trong link bot dán ở vài lượt gần nhất — căn khách đang đáp lại. SRS-5.1zzzzzzz288: lời bot gần nhất có link mà nhắc NHIỀU căn
        thì không đoán (bản trước lấy căn đầu → câu hỏi / lịch hẹn có thể tới nhầm chủ nhà); `_ma_link_gan_nhat` cho biết các căn đó để hỏi lại."""
        ma = Engine._ma_link_gan_nhat(conv)
        return ma if len(ma) == 1 else []

    @staticmethod
    def _ma_link_gan_nhat(conv: Conversation) -> list[str]:
        from .anh_can import ma_can_trong_loi
        for t in reversed(conv.history[-6:]):
            if t.role == "assistant" and t.content:
                ma = ma_can_trong_loi(t.content)
                if ma:
                    return ma
        return []

    def _can_cua_chu(self, conv: Conversation) -> dict | None:
        """Giá rao của căn chủ nhà đang nói (SRS-5.1zzzzzzz233, đề xuất 28/10: chủ nhà hỏi thuế phí thì tính theo giá căn của mình như phía mua).
        Chỉ khi lượt này khách hỏi pháp lý; giá chữ đổi ra đồng bằng `parse_vnd` của DB (luật tiền một nguồn). Không giá / lỗi → None."""
        gia = str(conv.prop.fields.get("gia") or "").strip()
        doi = getattr(self._convstore, "_ngan_sach_vnd", None)
        if not conv.y_luot.get("hoi_phap_ly") or not gia or doi is None or conv.prop.is_rental:   # SRS-5.1zzzzzzz559: tiền thuê không phải giá sang tên
            return None
        try:
            v = doi(gia)
        except Exception as e:  # noqa: BLE001 — số tính sẵn là phần thêm
            log.warning("gia chu nha: %s", e)
            return None
        return {"price_vnd": v, "_ten": "căn của khách đang rao"} if v else None

    def _can_dang_noi(self, conv: Conversation, can: list[dict] | None = None) -> dict | None:
        """Căn khách mua đang nói tới (SRS-5.1zzzzzzz179 mục 3): mã trong link bot vừa dán → tìm trong `can` lượt này, không có thì tra kho; không mã → None."""
        ma = self._ma_can_bot_vua_nhac(conv)
        if not ma:
            return None
        for c in can or []:
            if str(c.get("code") or "").upper() == ma[0].upper():
                return c
        tra = getattr(self._convstore, "can_theo_ma", None)
        try:
            ds = tra(ma) if tra is not None else []
        except Exception as e:  # noqa: BLE001
            log.warning("can_dang_noi: %s", e)
            ds = []
        return ds[0] if ds else None

    def _khoi_hoi_du_an(self, conv: "Conversation") -> str:
        """Kho có ĐÚNG MỘT dự án cùng đường với căn mà khách chưa nói dự án khớp → bảo model hỏi xác nhận MỘT lần (SRS-5.1zzzzzzz181,
        chủ dự án 25/10: "nối project_id… có cần hỏi lại ko" → hỏi khi chưa chắc, gắn khi khách gật). Cờ `_goi_y_du_an` ghi tên đã hỏi
        (lưu cùng tin) nên không hỏi lại."""
        f = conv.prop.fields
        tra = getattr(self._convstore, "du_an_goi_y", None)
        if tra is None or conv.role == "buyer" or f.get("_goi_y_du_an") or not f.get("duong"):
            return ""
        try:
            with _do(conv, "du_an"):
                d = tra(f)
        except Exception as e:  # noqa: BLE001 — không hỏi lượt này, tin vẫn đi
            log.warning("du_an_goi_y lỗi: %s", e)
            return ""
        if not d or not d.get("name"):
            return ""
        f["_goi_y_du_an"] = str(d["name"])
        return (f'\n\nDỰ ÁN GỢI Ý (hệ thống tra kho dự án theo tên đường, KHÔNG phải khách nói): kho có dự án "{d["name"]}" ở cùng đường với căn '
                f"này, chưa chắc là cùng dự án. Việc lượt này (thay {NHAN_VIEC_LUOT}): hỏi khéo khách căn có thuộc dự án đó không (hệ thống chỉ "
                "hỏi một lần).")

    @staticmethod
    def _khoi_du_an_da_hoi(conv: "Conversation") -> str:
        """Lượt SAU khi bot hỏi dự án gợi ý: dặn lượt AI lập thao tác ghi `du_an` khi khách xác nhận (đúng một lượt, rồi đóng cờ)."""
        f = conv.prop.fields
        cu = str(f.get("_goi_y_du_an") or "")
        if not cu or cu.endswith("|xong"):
            return ""
        f["_goi_y_du_an"] = cu + "|xong"
        return (f'BOT VỪA HỎI căn này có thuộc dự án "{cu}" không (kho gợi ý theo tên đường). Khách xác nhận đúng (vd "đúng rồi", "ừ", "phải") → ghi '
                f'du_an = "{cu}", cụm trích = lời xác nhận của khách; khách nói không hoặc nêu tên khác → ghi theo lời khách hoặc để trống; '
                "không nhắc tới → không ghi.\n")

    def _gan_ke_thua(self, can: list[dict]) -> list[dict]:
        """Căn nối `project_id` → `_ke_thua` = phần CHUNG kế thừa từ dự án + mẫu nhà (SRS-5.1zzzzzzz283, khuôn 3 tầng của anh Luận: Project ⊕
        UnitType ⊕ Unit, căn thắng). Trước bản này dòng căn phía mua không mang gì của dự án — khách hỏi "căn này có hồ bơi không" thì bot không
        biết dù kho dự án có. Đọc mỗi dự án một lần mỗi lượt; kho lỗi thì bỏ qua, lượt vẫn đi."""
        lay = getattr(self._projects, "theo_id", None)
        if lay is None:
            return can
        nho: dict[str, Project | None] = {}
        for c in can:
            pid = str(c.get("project_id") or "")
            if not pid or c.get("_ke_thua"):
                continue
            if pid not in nho:
                try:
                    nho[pid] = lay(pid)
                except Exception as e:  # noqa: BLE001
                    log.warning("ke_thua: đọc dự án lỗi (%s)", type(e).__name__)
                    nho[pid] = None
            if nho[pid] is not None:
                c["_ke_thua"] = dong_ke_thua(nho[pid], c.get("unit_type"), c)
        return can

    @staticmethod
    def _chon_nhu_cau(conv: Conversation, bl: dict) -> None:
        """SRS-5.1zzzzzzz286 (chủ dự án 29/10: "Một khách có nhiều bộ nhu cầu (mua ở, mua đầu tư, tìm giùm con). cái này cần làm"): bản trước
        chỉ có MỘT `buyer_lead` — khách nói "tìm thêm căn cho con, căn hộ Q7 3 tỷ" thì đè mất khu vực / ngân sách của căn mua ở. AI đọc nghĩa:
        `nhu_cau_moi` = khách mở một bộ MỚI (căn khác, mục đích / người khác) → cất bộ đang nói, mở bộ mới mang nhãn `nhu_cau`; `nhu_cau` trùng
        nhãn một bộ đã cất → quay lại bộ đó. Nhãn lệch chữ mà không có `nhu_cau_moi` thì KHÔNG đẻ bộ (tránh tách bộ vì AI gọi tên khác đi)."""
        cur = conv.buyer_lead
        nhan = str(bl.get("nhu_cau") or "").strip()[:40]

        def chuan(s: str) -> str:
            return " ".join(unicodedata.normalize("NFC", s).lower().split())

        # Khách thôi tìm một bộ ("khỏi tìm cho con nữa") — AI đọc nghĩa, ghi nhãn bộ đó; code chỉ so nhãn AI ghi với nhãn đã có, không dò chữ khách.
        thoi = chuan(str(bl.get("nhu_cau_thoi") or ""))
        for l in ([cur] if cur is not None else []) + list(conv.nhu_cau_khac):
            if thoi and chuan(nhan_nhu_cau(l)) == thoi:
                l.fields["_thoi_tim"] = "1"
        if cur is None:
            return
        if not bl.get("nhu_cau_moi") and (not nhan or chuan(nhan) == chuan(nhan_nhu_cau(cur))):
            # SRS-5.1zzzzzzz291 (bắn thử ban-thu-mua 29/10: khách hỏi lại căn Quận 5 sau khi mở bộ "cho con" → Haiku chép Quận 5 / 5 tỷ / nhà phố
            # từ lịch sử vào bộ "cho con", đè mất Quận 7 / 3 tỷ): ô AI ghi TRÙNG HẲN một bộ đã cất (≥ 2 trong khu vực / ngân sách / loại) và
            # khác bộ đang nói → đó là bộ đã cất, quay về bộ đó thay vì ghi đè. So dữ liệu AI ghi, không dò chữ khách.
            khoa = [k for k in ("khu_vuc", "ngan_sach", "loai_bds") if str(bl.get(k) or "").strip()]

            def giong(l: BuyerLead) -> bool:
                return all(chuan(str(getattr(l, k, None) or l.fields.get(k) or "")) == chuan(str(bl[k])) for k in khoa)

            cu = next((l for l in conv.nhu_cau_khac if giong(l)), None) if len(khoa) >= 2 and not giong(cur) else None
            if cu is not None:
                conv.nhu_cau_khac = [cur] + [l for l in conv.nhu_cau_khac if l is not cu and l is not cur]
                conv.buyer_lead = cu
                cu.fields.pop("_thoi_tim", None)
            return
        if not nhan:
            return

        if bl.get("nhu_cau_moi") is True:
            if not (nhu_cau_cua(cur).keys() - {"loai_giao_dich", "nhu_cau"}):
                return   # bộ đang nói còn trống — dùng luôn cho nhãn mới, khỏi để lại bộ rỗng
            if not cur.fields.get("nhu_cau"):
                cur.fields["nhu_cau"] = nhan_nhu_cau(cur) or nhan_tu_du_lieu(cur)   # SRS-291: nhãn AI gọi lại được ("nhà phố Quận 5")
            conv.nhu_cau_khac = [cur] + [l for l in conv.nhu_cau_khac if l is not cur]
            conv.buyer_lead = BuyerLead(user_key=conv.user_key)
            return
        cu = next((l for l in conv.nhu_cau_khac if chuan(nhan_nhu_cau(l)) == chuan(nhan)), None)
        if cu is not None and chuan(nhan_nhu_cau(cur)) != chuan(nhan) and chuan(nhan) != thoi:
            conv.nhu_cau_khac = [cur] + [l for l in conv.nhu_cau_khac if l is not cu and l is not cur]
            conv.buyer_lead = cu
            cu.fields.pop("_thoi_tim", None)   # khách quay lại nói bộ đã thôi → tìm lại

    @staticmethod
    def _loc_nhu_cau(conv: Conversation, fields: dict, bang_chung: dict) -> tuple[dict, list[tuple[str, Any, str]]]:
        """Cổng trích cho ô nhu cầu khách mua ghi bằng công cụ (vòng agent gộp, SRS-5.1zzzzzzz380): cùng nguyên tắc ô tin (`_gia_tri_ghi`) —
        ô chỉ ghi điều KHÁCH nói: cụm AI trích (hoặc chính giá trị) nằm nguyên trong lời khách lượt này (`_trich_dan_khop`); ô số nhận khi mọi
        số của cụm trích có trong lời khách (`_so_khop`); giá trị không đổi thì giữ. Nhãn bộ nhu cầu (`nhu_cau*`) là nhãn AI đặt, so nhãn ở
        `_chon_nhu_cau` (SRS-287) — không phải lời khách. Trả (ô nhận, [(ô, giá trị, lý do bỏ)])."""
        loi, lead = conv.loi_khach_luot, conv.buyer_lead
        giu: dict = {}
        bo: list[tuple[str, Any, str]] = []
        for k, v in (fields or {}).items():
            if v in (None, "", [], {}):
                continue
            if k in _NHAN_NHU_CAU:
                giu[k] = v
                continue
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                v = str(v)
            if not isinstance(v, str):
                bo.append((k, v, "giá trị không phải chữ"))
                continue
            cu = (getattr(lead, k, None) or lead.fields.get(k)) if lead is not None else None
            bc = bang_chung.get(k) if isinstance((bang_chung or {}).get(k), str) else None
            if cu == v or any(_trich_dan_khop(x, loi) for x in (bc, v)) or (k in _O_SO_MUA and bc and _so_khop(bc, v, loi)):
                giu[k] = v
            else:
                bo.append((k, v, "cụm trích không nằm nguyên trong lời khách"))
        if bo:
            log.warning("Bỏ ô nhu cầu (không bằng chứng): %s", [k for k, _v, _l in bo])   # chỉ tên ô, không giá trị
        return giu, bo

    def _can_goi_y(self, conv: Conversation) -> list[dict]:
        """Căn gợi ý cho khách mua, bỏ căn khách đã chê / chính khách rao (SRS-5.1zzzzzzz175, 560) — MỘT cửa cho cả lượt lập thao tác lẫn lượt trả lời."""
        kho = self._convstore
        lay = getattr(kho, "can_khong_hop", None)
        return kho.can_phu_hop(conv.buyer_lead, loai_tru=lay(conv.user_key) if lay is not None else None)

    def _lenh_tra_loi_khach(self, ma: str, ma_cau: str | None, tra_loi: str) -> str:
        """Lệnh admin "#mã[/mã câu]: câu trả lời" (SRS-5.1zzzzzzz70) → lời đáp cho admin. SRS-5.1zzzzzzz552 (audit 25/11 P0): chỉ chuyển khi rõ
        MỘT câu (tin chỉ có một câu chờ, hoặc admin ghi mã câu); nhiều câu thì liệt kê cho admin chọn — không đoán khách. Câu xác nhận lịch: AI
        đọc lời admin, chỉ chốt lịch khi đồng ý đúng giờ khách hẹn; còn lại khách nhận nguyên lời (đã che số / link)."""
        kho = self._convstore
        try:
            ds = kho.cau_cho_theo_ma(ma)
        except Exception as e:  # noqa: BLE001
            log.warning("Lệnh trả lời: đọc câu chờ lỗi (%s)", type(e).__name__)
            return f"Em chưa đọc được câu chờ của #{ma}, nhắn lại giúp em sau ít phút nha."
        if ds is None:
            return f"Em không thấy tin #{ma} ạ."
        if ma_cau:
            ds = [c for c in ds if c["ma_ngan"] == ma_cau]
        if not ds:
            return f"Tin #{ma} hiện không có câu khách hỏi nào đang chờ" + (f" với mã /{ma_cau}" if ma_cau else "") + " ạ."
        if len(ds) > 1:
            dong = "\n".join(f"- #{ma}/{c['ma_ngan']} · khách {c['ten_khach'] or '(chưa biết tên)'} · "
                             + (f"xác nhận lịch xem {c['gio']}".rstrip() if c["question"] == "xac_nhan_lich" else f"hỏi “{c['question'][:120]}”")
                             for c in ds)
            return (f"Tin #{ma} đang có {len(ds)} câu khách chờ, em chưa chuyển để khỏi nhầm khách:\n{dong}\n"
                    f"Nhắn lại kèm mã câu giúp em, ví dụ “#{ma}/{ds[0]['ma_ngan']}: {tra_loi[:40]}”.")
        c = ds[0]
        lich = c["question"] == "xac_nhan_lich"
        chot = False
        if lich and c.get("viewing_id"):
            dong_y, luc_xem = self._doc_y_chot_lich(c.get("gio") or "", tra_loi)
            chot = bool(dong_y and kho.chot_lich(c["viewing_id"], luc_xem))
        if not kho.tra_loi_cau_hoi(c["id"], tra_loi):
            return f"Em chưa chuyển được câu trả lời về #{ma} (lỗi kho), nhắn lại giúp em nha."
        ten = c["ten_khach"] or "khách"
        if lich:
            return (f"Em đã báo {ten}: lịch xem #{ma} đã chốt." if chot
                    else f"Em đã chuyển nguyên lời cho {ten}; lịch xem #{ma} chưa chốt (lời này chưa phải đồng ý đúng giờ khách hẹn).")
        return f"Em đã chuyển câu trả lời về #{ma} cho {ten} rồi ạ."

    def _doc_y_chot_lich(self, gio: str, loi: str) -> tuple[bool, str | None]:
        """AI đọc lời admin về lịch xem (SRS-5.1zzzzzzz552): đồng ý CHỈ KHI cho xem đúng giờ khách hẹn, không đổi, không kèm điều kiện.
        Lỗi / không chắc → (False, None): khách nhận nguyên lời, lịch chưa chốt — không báo "đã chốt" sai. SRS-5.1zzzzzzz553 (audit 25/11 P2):
        cùng lượt đọc ra ngày giờ buổi xem (`luc_xem`, ISO) để hẹn hỏi cảm nhận sau xem; không đọc ra thì None — lịch vẫn chốt, chỉ không hỏi."""
        schema = {"type": "object", "properties": {
            "dong_y": {"type": "boolean"},
            "luc_xem": {"type": "string", "description": "Ngày giờ buổi xem đã hẹn, dạng YYYY-MM-DD HH:MM theo giờ Việt Nam; thiếu ngày hoặc giờ thì để trống"},
        }, "required": ["dong_y"]}
        he = ("Khách mua hẹn đi xem nhà lúc: " + (gio or "(không rõ giờ)") + ". Tin dưới là lời admin nhắn sau khi hỏi chủ nhà về lịch đó. "
              "dong_y = true CHỈ KHI lời đó đồng ý cho xem đúng giờ khách hẹn (\"ok\", \"được em\", \"chủ ok 15h thứ 7\" khi khách hẹn 15h thứ 7). "
              "Đổi giờ / ngày, hỏi lại, kèm điều kiện, từ chối hoặc không rõ → false. Bây giờ là " + hom_nay_vn() + " (giờ Việt Nam).")
        try:
            kq = self._provider.extract(he, [Message("user", (loi or "")[:500])], schema)
        except Exception as e:  # noqa: BLE001
            log.warning("Đọc lời chốt lịch lỗi (%s) — không chốt", type(e).__name__)
            return False, None
        if not (isinstance(kq, dict) and kq.get("dong_y") is True):
            return False, None
        return True, luc_xem_iso(kq.get("luc_xem"))

    def _viec_mua(self, conv: Conversation, text: str) -> tuple[list[str], list[dict]]:
        """Ghi việc khách mua vừa nói (quan tâm / hẹn xem / hỏi chủ nhà) lên DB — chỉ khi mã căn có thật và đang hiện; ý việc do AI đọc
        (SRS-5.1zzzzzzz281). Trả (câu tả việc đã ghi cho model, danh sách căn đưa vào lời đáp)."""
        kho = self._convstore
        # SRS-5.1zzzzzzz184: khách mua hỏi thông tin dự án → tra kho `projects` + kiến thức chủ dự án. SRS-5.1zzzzzzz281: tên dự án theo ý AI đọc
        # (AI sửa tên gõ sai / tắt được) — tra kho là việc chỉ đọc, kho trả "không khớp" thì bot nói chưa có.
        ten_da = str((conv.y_luot.get("mua") or {}).get("hoi_du_an") or "").strip()
        if ten_da and getattr(kho, "tra_du_an", None) is not None:
            try:
                with _do(conv, "du_an"):
                    nghia = getattr(self._dia_danh, "du_an_theo_nghia", None)
                    conv.y_luot["du_an_mua"] = kho.tra_du_an(ten_da, theo_nghia=nghia) if nghia else kho.tra_du_an(ten_da)
            except Exception as e:  # noqa: BLE001 — không có khối dự án thì bot không có dữ kiện, nhưng lượt vẫn đi
                log.warning("tra_du_an lỗi: %s", e)
        mua0 = conv.y_luot.get("mua") or {}
        # SRS-5.1zzzzzzz250 (chủ dự án 28/10: mục 3 "có địa chỉ hết rồi mà"): "quận X có dự án gì" → dự án trong kho chung theo khu.
        khu = str(mua0.get("du_an_khu_vuc") or "").strip()
        if khu and getattr(kho, "du_an_theo_khu", None) is not None:
            chuan = str(mua0.get("du_an_khu_vuc_chuan") or "").strip() or khu
            conv.y_luot["du_an_khu"] = {"khu": chuan, "ds": kho.du_an_theo_khu(chuan)}
        # SRS-5.1zzzzzzz250 (mục 4 + 7): khách tìm căn / xin bảng căn còn bán TRONG một dự án → căn đang rao nối project_id của dự án đó.
        ten_tim = str(mua0.get("tim_du_an") or "").strip()
        can_da: list[dict] = []
        if ten_tim and getattr(kho, "tra_du_an", None) is not None:
            kq = kho.tra_du_an(ten_tim)
            if kq.get("khop") in ("ro", "gan") and isinstance(kq.get("du_an"), dict) and getattr(kho, "can_trong_du_an", None) is not None:
                thue = getattr(conv.buyer_lead, "loai_giao_dich", "mua") == "thue"
                can_da = kho.can_trong_du_an(str(kq["du_an"].get("id") or ""), thue=thue, user_key=conv.user_key)
                if conv.buyer_lead is not None:   # nhớ qua lượt: câu hỏi sau về "dự án đó" đi tới chủ nhà trong dự án (mục 7)
                    conv.buyer_lead.fields["_du_an_id"] = str(kq["du_an"].get("id") or "")
                    conv.buyer_lead.fields["_du_an_ten"] = str(kq["du_an"].get("name") or "")
            conv.y_luot["can_du_an"] = {**kq, "can": can_da}
        if getattr(kho, "khach_mua", None) is None:
            return [], []
        lead = conv.buyer_lead
        nhu_cau = nhu_cau_cua(lead)   # bộ ĐANG NÓI → `buyers.preferences` (chỗ đọc cũ / CRM); mọi bộ → `buyer_needs` (SRS-5.1zzzzzzz286)
        bid = kho.khach_mua(conv.user_key, None, nhu_cau or None)
        if bid and lead is not None and getattr(kho, "ghi_nhu_cau", None) is not None:
            kho.ghi_nhu_cau(bid, lead, conv.nhu_cau_khac)
        mua = conv.y_luot.get("mua") or {}
        ma = [m for m in (mua.get("ma_can") or []) if isinstance(m, str) and m.strip()]
        if not ma and (mua.get("hen_xem") or mua.get("quan_tam") is True or mua.get("hoi_chu_nha") or mua.get("xin_anh") is True
                       or mua.get("khong_hop") is True):
            # SRS-5.1zzzzzzz153: khách đáp lại căn bot VỪA giới thiệu (tin báo căn mới / lời gợi ý có link) mà không gõ mã — lấy mã từ link trong
            # lời bot gần nhất. Bản trước chỉ nhận mã AI đọc ra, nên "xem thử thứ 7 được không" sau tin báo căn mới không ghi được lịch.
            ma = self._ma_can_bot_vua_nhac(conv)
            mo_ho = [] if ma else self._ma_link_gan_nhat(conv)   # lời bot vừa nhắc ≥ 2 căn, khách không nói căn nào
            if not ma and not mo_ho and mua.get("hen_xem") and getattr(kho, "lich_xem_cua", None) is not None:
                lich = kho.lich_xem_cua(conv.user_key)   # "đổi sang 5h chiều nhé": khách chỉ có một lịch thì là căn đó (SRS-5.1zzzzzzz560)
                ma = [str(lich[0].get("listing_code") or "")] if len(lich) == 1 else []
        else:
            mo_ho = []
        nhac = kho.can_theo_ma(ma) if ma else []
        # SRS-5.1zzzzzzz375 (test chủ dự án 03/11: thêm nhu cầu "căn hộ thuê Q10, 2PN, 15 triệu" → bot báo chưa có căn dù kho có): `conv.can_mua`
        # tính ở lượt đọc ý TRƯỚC khi nhu cầu đổi — tra lại theo nhu cầu hiện tại (tim_nha nhớ 60 s theo tham số, cùng nhu cầu thì không gọi lại DB).
        co_san = can_da + [c for c in self._can_goi_y(conv) if c.get("id") not in {d.get("id") for d in can_da}]
        can = nhac + [c for c in co_san if c.get("id") not in {n.get("id") for n in nhac}]
        viec: list[str] = []
        # SRS-5.1zzzzzzz262 (bắn thử SRD 28/10: khách hỏi "nhà hẻm xe hơi đường Trần Bình Trọng quận 5 giá 10 tỷ còn không" — căn đó chưa lên web,
        # bot đáp "em có căn này hợp với anh" rồi kể một căn KHÁC): khách tả đúng MỘT căn đã thấy mà không có mã → lời đáp phải đối chiếu; không
        # khớp thì nói thẳng trước rồi mới gợi căn khác. Ý "căn cụ thể" do AI đọc (SRS-5.1zzzzzzz281: không so nguyên văn).
        # Cùng lớp (SRS-5.1zzzzzzz264): khách GÕ một mã căn không có căn nào đang hiện (đã bán / ẩn / gõ nhầm) → nói thẳng, không lờ đi rồi gợi căn khác.
        co_ma = {str(c.get(k) or "").upper() for c in nhac for k in ("code", "legacy_code")}
        ma_go = [m.strip().lstrip("#").upper() for m in (mua.get("ma_can") or []) if isinstance(m, str) and m.strip()]
        ma_khong_co = [m for m in ma_go if m and m in text.upper() and m not in co_ma]
        if ma_khong_co:
            viec.append(f"khách gõ mã căn {', '.join('#' + m for m in ma_khong_co)} nhưng hệ thống KHÔNG có căn đang rao nào mang mã đó (có thể đã "
                        "bán, tạm ẩn hoặc gõ nhầm): câu ĐẦU nói thẳng em chưa thấy căn mã đó, nhờ khách kiểm lại mã hoặc gửi link tin; có căn khác hợp "
                        "nhu cầu thì giới thiệu SAU và nói rõ đó là căn KHÁC")
        cu_the = str(mua.get("can_cu_the") or "").strip()
        if cu_the and not nhac and not ma_khong_co:
            viec.append(f"khách hỏi đúng MỘT căn cụ thể đã thấy ở đâu đó (\"{cu_the}\") mà không có mã: đối chiếu với các căn em đang có — KHÔNG "
                        "căn nào khớp đúng căn khách tả (cùng đường VÀ cùng giá / diện tích) thì câu ĐẦU nói thẳng em chưa thấy đúng căn đó trên hệ "
                        "thống (có thể đã bán hoặc chưa đăng), rồi mới giới thiệu căn gần nhất và nói rõ đó là căn KHÁC; KHÔNG nói \"em có căn này\" "
                        "như thể đúng căn khách hỏi")
        # SRS-5.1zzzzzzz175: khách bảo đừng báo căn mới nữa / xin báo lại — cờ `buyers.bao_can_moi`, vòng `bao_can_moi` đọc.
        if bid and mua.get("ngung_bao") in ("tat", "bat") and kho.ngung_bao_can(bid, mua["ngung_bao"] == "tat"):
            viec.append("khách KHÔNG muốn nhận tin tự động báo căn mới: hệ thống ĐÃ TẮT — nói ngắn là em không gửi tin báo căn nữa, khách cần "
                        "thì nhắn em bất cứ lúc nào; KHÔNG hỏi lý do, KHÔNG nài" if mua["ngung_bao"] == "tat" else
                        "khách xin được báo khi có căn mới: hệ thống ĐÃ BẬT — nói ngắn có căn hợp nhu cầu em nhắn liền (trong giờ 8–21h)")
        huy = mua.get("huy_hen") or []
        sach = lambda ds: {str(m).strip().lstrip("#").upper() for m in ds}   # noqa: E731
        if bid and huy and not (mua.get("hen_xem") and sach(huy) <= sach(ma)):   # huỷ + hẹn lại cùng căn = đổi giờ, `ghi_hen_xem` lo
            try:
                da_huy, lich = kho.huy_hen_xem(bid, huy)
            except Exception as e:  # noqa: BLE001
                log.warning("huy_hen_xem lỗi: %s", e)
                viec.append("khách muốn huỷ lịch xem nhưng em CHƯA huỷ được (lỗi hệ thống): nói thật, nhờ khách nhắn lại sau ít phút")
            else:
                viec.append("ĐÃ HUỶ lịch xem " + ", ".join(f"#{v.get('listing_code')} ({v.get('time_text') or '?'})" for v in da_huy) + " và đã báo người phụ "
                            "trách: nói ngắn đã huỷ, KHÔNG hỏi lý do, KHÔNG nài" if da_huy else
                            "khách muốn huỷ lịch xem mà đang có nhiều lịch (" + "; ".join(f"#{v.get('listing_code')} {v.get('time_text') or ''}" for v in lich)
                            + "): hỏi MỘT câu ngắn huỷ lịch nào; em CHƯA huỷ gì" if lich else
                            "khách muốn huỷ lịch xem nhưng hệ thống KHÔNG có lịch nào còn hiệu lực: nói thật ngắn gọn")
        # SRS-5.1zzzzzzz175: khách chê căn → ghi `interests` khong_hop + lý do nguyên văn; không gợi / không báo lại căn đó.
        khong_hop = mua.get("khong_hop") is True
        if khong_hop:
            if not nhac:
                viec.append("khách chê một căn nhưng chưa rõ căn nào: hỏi lại MỘT câu ngắn xem căn nào không hợp (câu hỏi DUY NHẤT của lượt), KHÔNG giới thiệu căn mới")
            elif bid:
                ly_do = str(mua.get("ly_do") or "").strip()   # SRS-5.1zzzzzzz281: lý do theo ý AI đọc
                if kho.ghi_khong_hop(bid, nhac, ly_do, conv.user_key):
                    bo = {c.get("id") for c in nhac}
                    can = [c for c in can if c.get("id") not in bo]
                    viec.append("ghi căn " + ", ".join(f"#{c.get('code')}" for c in nhac) + " KHÔNG HỢP với khách"
                                + (f" (lý do khách nói: \"{ly_do}\")" if ly_do else "")
                                + ": hệ thống sẽ không gợi / không báo lại căn đó. Nói ngắn đã ghi nhận, KHÔNG thuyết phục lại; có căn khác trong "
                                "CĂN ĐANG RAO thì giới thiệu căn kế, không thì hỏi MỘT câu khách muốn khác đi điểm nào (câu hỏi DUY NHẤT của lượt)")
        # SRS-5.1zzzzzzz148, SRS-5.1zzzzzzz388: số điện thoại lấy từ lời khách (dữ liệu có khuôn). Có lịch hẹn chờ → ghi vào lịch;
        # chưa có lịch → lưu vào hồ sơ khách và báo admin hỗ trợ (bảo toàn 100% lead, không để sót).
        sdt = tim_sdt(text)
        if bid and sdt and kho.ghi_sdt_hen_xem(bid, sdt):
            # SRS-5.1zzzzzzz417: lịch của lượt này ghi ở dưới (sau khi rõ căn) — tính luôn vào sự thật để không nói "chưa có lịch" sai.
            lich = self._lich_cho(kho, bid) or ([{"listing_code": c.get("code"), "time_text": mua.get("hen_xem")} for c in nhac[:3]]
                                                 if mua.get("hen_xem") and nhac and len(mo_ho) <= 1 else [])
            viec.append(agent_mua.ket_qua_luu_sdt(lich) + " (cảm ơn ngắn, KHÔNG đọc lại số; nhắc khách \"chú ý điện thoại\", KHÔNG dùng chữ \"máy\")")
        elif bid and lead is not None and lead.fields.get("_da_xin_sdt") and giong_sdt_sai(text):
            # SRS-5.1zzzzzzz161: bot đã xin số mà khách gõ dãy giống số điện thoại nhưng sai độ dài / đầu số — không ghi, không cảm ơn như đã nhận.
            viec.append("số điện thoại khách vừa gõ KHÔNG đúng (số điện thoại di động VN gồm đúng 10 chữ số và bắt đầu bằng số 0, số khách gõ đang thiếu hoặc thừa chữ số) nên em CHƯA ghi được: "
                        "KHÔNG cảm ơn, KHÔNG nói đã nhận / đã ghi số, KHÔNG hứa người phụ trách sẽ gọi; nói nhẹ số chưa đủ và xin khách gõ lại "
                        "lại cho đúng (một câu ngắn, nhắc nhẹ cấu trúc: 10 số, bắt đầu bằng 0)")
        # Một dòng mỗi lượt khách mua có ý hẹn / quan tâm (SRS-5.1zzzzzzz153, bắn thử 23/10 `ban-thu-vm` hụt lịch mà journal không nói hụt ở
        # AI đọc ra, ở mã căn hay ở ghi DB): chỉ cờ — không ghi lời khách.
        if mua:
            log.warning("Mua: AI hẹn=%s quan_tâm=%s mã_AI=%d mã_link=%s căn_khớp=%d khách_id=%s", bool(mua.get("hen_xem")),
                        mua.get("quan_tam") is True, len([m for m in (mua.get("ma_can") or []) if isinstance(m, str)]),
                        bool(self._ma_can_bot_vua_nhac(conv)), len(nhac), bool(bid))
        # SRS-5.1zzzzzzz169: khách xin ảnh (kể cả xin lại trong 24 giờ) → server gửi ảnh qua `xin_anh`; bản trước chỉ gửi khi lời bot có link và
        # chặn 24 giờ, nên khách xin lại thì bot chỉ nhắc "ảnh em gửi ở trên".
        if mua.get("xin_anh") is True:
            if not nhac:
                viec.append("khách xin xem ảnh nhưng chưa rõ căn nào: hỏi lại MỘT câu ngắn xem khách muốn xem ảnh căn nào (câu hỏi DUY NHẤT của lượt), KHÔNG hứa gửi ảnh")
            else:
                co_anh = [c for c in nhac if c.get("code") and c.get("_so_anh") != 0]
                # SRS-5.1zzzzzzz232 (chủ dự án 28/10: "nói thật, không gửi lại", "có thể xin thêm ảnh"): căn đã gửi đủ mọi ảnh thì không gửi lại —
                # bot nói thật căn có N ảnh, em đã gửi đủ, và hỏi khách có muốn em xin chủ nhà thêm ảnh không.
                het = [c for c in co_anh if da_gui_het(conv.user_key, str(c["code"]), c.get("_so_anh"))]
                con = [c for c in co_anh if c not in het]
                if con:
                    conv.y_luot["xin_anh"] = [str(c["code"]) for c in con]
                    viec.append("hệ thống gửi ảnh " + ", ".join(f"#{c['code']}" for c in con) + " NGAY SAU tin này: nói ngắn là em gửi ảnh "
                                "(KHÔNG dán lại link, KHÔNG nói \"đã gửi ở trên\" hay \"ảnh ở trên\")")
                # SRS-5.1zzzzzzz254 (chủ dự án 28/10: "em xin chủ nhà ảnh … cái này cần thiết"): hết ảnh / chưa có ảnh → nhờ chủ nhà gửi thêm
                # NGAY (đường `info_requests`, chủ nhà gửi ảnh thì lõi báo lại khách) — không hỏi khách "có muốn em xin không".
                for c in het:
                    xin = bool(bid and kho.xin_them_anh(bid, c))
                    viec.append(f"căn #{c['code']} chỉ có {c['_so_anh']} ảnh và em ĐÃ gửi đủ cả {c['_so_anh']} ảnh ở trên — lượt này KHÔNG có ảnh nào "
                                "gửi kèm: nói thật như vậy, KHÔNG nói đang gửi / gửi lại / \"kéo lên xem ảnh em vừa gửi\"; "
                                + ("em ĐÃ nhắn chủ nhà xin thêm ảnh — nói ngắn có ảnh mới em báo khách ngay, KHÔNG hỏi thêm về ảnh" if xin
                                   else "KHÔNG hứa xin thêm ảnh"))
                if not co_anh:
                    xin = any([bid and c.get("id") and kho.xin_them_anh(bid, c) for c in nhac if c.get("_so_anh") == 0])
                    viec.append("căn khách xin ảnh CHƯA có ảnh nào trên hệ thống: nói thật là chưa có, KHÔNG hứa gửi ảnh ngay; "
                                + ("em ĐÃ nhắn chủ nhà xin ảnh — nói ngắn có ảnh em báo khách ngay (khách muốn thì vẫn hẹn xem trực tiếp được)" if xin
                                   else "khách muốn thì hẹn xem trực tiếp, KHÔNG nói em đã xin chủ nhà"))
        hoi_da = str(mua.get("hoi_chu_nha") or "").strip()
        if len(mo_ho) > 1 and (hoi_da or mua.get("hen_xem")) and not (mua.get("xin_anh") is True or mua.get("khong_hop") is True):
            viec.append("khách muốn " + ("hỏi chủ nhà" if hoi_da else "hẹn xem") + " nhưng em vừa nhắc nhiều căn (" + ", ".join(f"#{m}" for m in mo_ho)
                        + ") và chưa rõ căn nào: hỏi lại MỘT câu ngắn khách nói căn nào (gọi căn bằng loại + đường, không đọc mã — câu hỏi DUY "
                          "NHẤT của lượt); em CHƯA chuyển / CHƯA ghi gì")
        if bid and not nhac and hoi_da and not mo_ho:   # SRS-5.1zzzzzzz280: câu AI viết lại theo ý khách — nhận luôn (quyết định chủ dự án)
            # SRS-5.1zzzzzzz250 (chủ dự án 28/10 mục 7: "hỏi chủ nhà có căn hoặc nhà đang rao bán gắn với địa chỉ này trước, nếu ko có nữa thì
            # hỏi admin"): câu về một DỰ ÁN (tầng, căn còn lại…) mà khách không chỉ căn nào → hỏi chủ nhà của một căn đang rao trong dự án đó
            # (đường `info_requests` sẵn có: chủ nhà 12 giờ, quá hạn sang admin); dự án chưa có căn nào → báo admin một lần (hạn 5 giờ).
            pid = str((conv.buyer_lead.fields if conv.buyer_lead else {}).get("_du_an_id") or "")
            ten = str((conv.buyer_lead.fields if conv.buyer_lead else {}).get("_du_an_ten") or "")
            if pid:
                trong = can_da or (kho.can_trong_du_an(pid, user_key=conv.user_key) if getattr(kho, "can_trong_du_an", None) is not None else [])
                if trong and kho.ghi_hoi_chu_nha(bid, trong[0], hoi_da):
                    viec.append(f"chuyển câu \"{hoi_da}\" về dự án {ten} cho chủ nhà có căn #{trong[0].get('code')} trong dự án — báo khách MỘT "
                                "lần là đã chuyển, chủ nhà trả lời thì hệ thống tự nhắn, không hứa giờ")
                elif not trong and conv.buyer_lead is not None and conv.buyer_lead.fields.get("_da_bao_admin_du_an") != hoi_da:
                    conv.buyer_lead.fields["_da_bao_admin_du_an"] = hoi_da
                    conv.y_luot["can_nguoi_that"] = f"Khách mua hỏi về dự án {ten}: \"{hoi_da[:200]}\" — kho chưa có căn đang rao trong dự án để hỏi chủ nhà, nhờ admin trả lời"
                    conv.y_luot["bao_admin_he_thong"] = True
                    viec.append(f"dự án {ten} chưa có căn đang rao để hỏi chủ nhà: em ĐÃ chuyển câu \"{hoi_da}\" cho bộ phận phụ trách — nói ngắn "
                                "em hỏi lại rồi báo khách, KHÔNG đoán câu trả lời")
        if not (bid and nhac):
            conv.y_luot["lich_cho"] = self._lich_cho(kho, bid)
            return viec, can[:4]
        dich = nhac[:3]   # SRS-5.1zzzzzzz288: khách hỏi / hẹn NHIỀU căn AI đọc ra → mỗi căn một yêu cầu (bản trước chỉ căn đầu nhận)

        def ten(c: dict) -> str:   # căn gọi bằng loại + đường để khách thấy đúng căn (lời bot không đọc mã)
            noi = ", ".join(str(c[k]) for k in ("street", "district") if c.get(k))
            return f"#{c.get('code')}" + (f" ({noi})" if noi else "")
        hen = str(mua.get("hen_xem") or "").strip()
        hoi = str(mua.get("hoi_chu_nha") or "").strip()
        # Giờ hẹn theo ý AI đọc (SRS-5.1zzzzzzz281: "mai 9h" → "9h sáng thứ 6" vẫn nhận; lịch chờ chủ nhà xác nhận rồi mới báo khách).
        # SRS-5.1zzzzzzz280 (chủ dự án 29/10: "kệ hallucinate"): câu hỏi chủ nhà do AI viết lại theo ý khách — KHÔNG so nguyên văn với lời khách
        # (bản trước so ở đây lần hai, sau `_loc_viec_mua`, nên câu AI sửa chính tả / diễn lại vẫn bị bỏ).
        if not khong_hop and (mua.get("quan_tam") is True or hen or hoi) and kho.ghi_quan_tam(bid, [c["code"] for c in nhac if c.get("code")]):
            viec.append("ghi khách quan tâm căn " + ", ".join(f"#{c.get('code')}" for c in nhac))
        kq_hen = {c["id"]: kho.ghi_hen_xem(bid, c, hen) for c in (dich if hen else [])}
        da_hen = [c for c in dich if kq_hen.get(c.get("id"))]
        conv.y_luot["_da_ghi_hen_xem"] = {c.get("id") for c in da_hen}   # SRS-292: vòng agent không ghi lại căn này
        if da_hen:
            viec.append(f"{'ĐỔI GIỜ' if 'doi' in kq_hen.values() else 'ghi'} lịch hẹn xem {', '.join(ten(c) for c in da_hen)} ({hen}) — chờ xác nhận với chủ nhà rồi báo lại khách; nói rõ căn nào "
                        "(loại + đường) để khách thấy đúng căn")
            if lead is not None and not lead.fields.get("_da_xin_sdt") and not sdt:
                # Xin số MỘT lần (cờ ở hồ sơ nhu cầu, qua khởi động lại vẫn nhớ); khách không muốn thì thôi, không ép, không hứa gì thêm.
                lead.fields["_da_xin_sdt"] = "1"
                viec.append("xin khách MỘT số điện thoại để người phụ trách gọi xác nhận lịch (một câu ngắn — câu hỏi DUY NHẤT của lượt, lượt này chưa hỏi xác nhận lịch; khách không muốn để thì thôi, đừng nài)")
        da_hoi = [c for c in (dich if hoi else []) if kho.ghi_hoi_chu_nha(bid, c, hoi)]
        conv.y_luot["_da_ghi_hoi_chu_nha"] = {c.get("id") for c in da_hoi}
        if da_hoi:
            viec.append(f"chuyển câu \"{hoi}\" về {', '.join(ten(c) for c in da_hoi)} cho chủ nhà — báo khách MỘT lần là đã chuyển, chủ nhà trả lời thì hệ thống tự nhắn, không hứa giờ; nói rõ "
                        "căn nào (loại + đường) để khách thấy đúng căn")
        conv.y_luot["lich_cho"] = self._lich_cho(kho, bid)
        return viec, can[:4]

    def _viec_so_kia(self, conv: Conversation) -> str | None:
        """SRS-5.1zzzzzzz417: lượt đầu sau khi khách đổi số Zalo (`_doi_so`) — việc khách đang có ở số kia (còn nguyên), None nếu không có."""
        if not conv.y_luot.get("_doi_so"):
            return None
        if conv.role == "seller" and conv.buyer_lead is not None:
            return "tìm mua / thuê"
        if conv.role == "buyer" and (conv.prop.fields_khach() or any(not self._is_stub_listing(li) for li in conv.listings)):
            return "gửi bán / cho thuê"
        return None

    @staticmethod
    def _lich_cho(kho, bid) -> list[dict]:
        """Lịch hẹn xem khách đang chờ xác nhận (đã ghi DB) — đưa vào lời đáp để bot không hỏi lại / tự thêm ngày (SRS-5.1zzzzzzz157)."""
        lay = getattr(kho, "lich_dang_cho", None)
        return lay(bid) if lay is not None and bid else []

    def _go_ma_can_dang_hien(self, conv: Conversation) -> bool:
        """Tin khách vừa nhắn có mã tin dạng "#XXXXXXXX" của một căn ĐANG HIỆN trên hệ thống (`KhoNguoiMua.can_theo_ma`) — SRS-5.1zzzzzzz273.
        Kho không có / lỗi → False."""
        tra = getattr(self._convstore, "can_theo_ma", None)
        cuoi = next((t.content for t in reversed(conv.history) if t.role == "user"), "")
        ma = [m.upper() for m in re.findall(r"#([0-9A-Za-z][0-9A-Za-z-]{3,19})", cuoi or "")]
        if tra is None or not ma:
            return False
        try:
            return bool(tra(ma))
        except Exception as e:  # noqa: BLE001
            log.warning("can_theo_ma lỗi: %s", e)
            return False

    def _ap_dung_ke_hoach(self, conv: Conversation, plan: dict) -> tuple[list[str], list[tuple]]:
        changed: set[str] = set()
        receipts: list[tuple] = []
        ops = [op for op in (plan.get("operations") or []) if isinstance(op, dict)]
        safe = [op for op in ops if op.get("op") not in _DESTRUCTIVE_OPS]
        destructive = [op for op in ops if op.get("op") in _DESTRUCTIVE_OPS]
        for op in safe:  # updates/adds/status apply immediately — they don't lose data
            self._apply_operation(conv, op, changed, receipts)
        ghi_su_that_cho(conv, plan)   # SRS-5.1zzzzzzz544 (P0-3): mã sự thật vào căn của thao tác, sau khi áp
        # DESTRUCTIVE ops (clear / bỏ / chỉ giữ) do NOT apply on first read — a misread or garbled
        # message must never silently wipe the rổ. Hold them for an explicit CONFIRM (handled at
        # the top of handle()). Skip the gate only when there's nothing real to lose.
        if destructive and self._basket_size(conv) > 0:
            conv.pending_destructive = destructive
            receipts.append(("confirm_destructive", self._describe_destructive(conv, destructive)))
        else:
            for op in destructive:
                self._apply_operation(conv, op, changed, receipts)
        return sorted(changed), receipts

    def _describe_destructive(self, conv: Conversation, ops: list[dict]) -> str:
        """A short description of what the pending unlist op(s) WOULD do, for the confirmation
        question — so a misread ('ẩn hết 5 căn?') is obvious. NB: this NEVER deletes data; it
        moves listings to 'không rao' (hidden but kept), reversible by rao-ing again."""
        n = self._basket_size(conv)
        for op in ops:
            if op.get("op") == "clear":
                return f"ngưng rao (ẩn) cả {n} căn"   # SRS-5.1zzzzzzz546: câu xác nhận đã nói "không xóa dữ liệu" — không chữ HOA, không lặp
            if op.get("op") == "keep_only":
                keep = ", ".join(self._op_targets(op)) or "(không rõ)"
                return f"chỉ giữ rao căn {keep}, ngưng rao (ẩn) các căn còn lại"
            if op.get("op") == "remove":
                drop = ", ".join(self._op_targets(op)) or "(không rõ)"
                return f"ngưng rao (ẩn) căn {drop}"
        return "đổi trạng thái rao các tin"

    def _apply_pending_destructive(self, conv: Conversation) -> tuple[list[str], list[tuple]]:
        """Apply the destructive op(s) the seller just CONFIRMED, then clear the pending state."""
        changed: set[str] = set()
        receipts: list[tuple] = []
        for op in conv.pending_destructive:
            self._apply_operation(conv, op, changed, receipts)
        conv.pending_destructive = []
        return sorted(changed), receipts

    @staticmethod
    def _plan_window(conv: Conversation) -> list[Message]:
        """The turns to plan from: everything AFTER the previous user turn — i.e. the latest
        user message plus the bot's turn(s) right before it (so a confirmation like 'nó đó em'
        resolves against the căn the bot just proposed), but NOT earlier user actions."""
        user_idxs = [i for i, t in enumerate(conv.history) if t.role == "user"]
        start = (user_idxs[-2] + 1) if len(user_idxs) >= 2 else 0
        return [Message(t.role, t.content) for t in conv.history[start:]]

    @staticmethod
    def _nho_yeu_cau_viet(prop: "Property", moi: list[str]) -> None:
        """Cộng dồn lời dặn cách viết vào ô hệ thống `_yeu_cau_viet` (" | ", mới nhất cuối, giữ `YEU_CAU_VIET_TOI_DA` dòng) — SRS-5.1zzzzzzz218."""
        ds = [x for x in (prop.fields.get("_yeu_cau_viet") or "").split(" | ") if x.strip()]
        for x in moi:
            if x and x not in ds:
                ds.append(x)
        prop.fields["_yeu_cau_viet"] = " | ".join(ds[-YEU_CAU_VIET_TOI_DA:])

    @staticmethod
    def _gia_tri_ghi(conv: "Conversation", k: str, v: str, bang_chung: dict) -> str | None:
        """Giá trị được ghi vào ô, hoặc None = bỏ. Ô tin chỉ ghi điều KHÁCH nói (SRS-5.1zzzzzzz73): giá trị đã có sẵn ở rổ thì
        giữ; mới / đổi thì cụm bằng chứng AI đưa phải nằm nguyên trong lời khách. Bắt lớp lỗi "AI ghi ô từ câu bot tự hỏi / tự
        suy" (19/10: bot hỏi "có để thương lượng nhẹ không", khách trả lời chuyện khác, ô thuong_luong vẫn thành "thương lượng
        nhẹ" rồi lên tin). SRS-5.1zzzzzzz86: cụm trích đúng mà GIÁ TRỊ thêm điều khách không nói (`_gia_tri_chong_do`) → ghi
        chính cụm khách nói, không ghi lời AI suy."""
        if k in _O_PHAN_LOAI:
            # Phân loại AI đọc theo nghĩa ("nhà phố" → nha_pho), không phải lời trích — lần ĐẦU ghi thẳng. ĐỔI loại đã chốt thì cụm
            # bằng chứng phải nằm trong tin khách VỪA nhắn (SRS-5.1zzzzzzz92): chat tester 20/10 loại lật phòng trọ ↔ nhà phố giữa các
            # lượt (khách chỉ kể "1 trệt 1 lầu 2pn"), bộ ô hỏi đổi theo, bộ đếm "lờ 2 lần" đếm sai, một câu bị hỏi 3 lần.
            cu = conv.prop.loai_hinh if k == "loai_hinh" else conv.prop.fields.get(k)
            if cu and cu != v:
                cuoi = next((t.content for t in reversed(conv.history) if t.role == "user"), "")
                bc = bang_chung.get(k) if isinstance(bang_chung.get(k), str) else None
                if not _trich_dan_khop(bc, cuoi):
                    log.warning("Giữ loại BĐS đã chốt: đổi loại cần cụm khách nói ở tin vừa nhắn")
                    conv.bo_luot.append((k, v, bc, "đã chốt loại khác; đổi loại cần cụm khách nói ở tin vừa nhắn"))
                    return None
            return v
        if any(li.prop.fields.get(k) == v for li in conv.listings):
            return v
        loi = conv.loi_khach_luot
        hinh_thuc = _gia_tri_la_cau(k, v, next((t.content for t in reversed(conv.history) if t.role == "user"), ""),
                                    k in (conv.y_luot.get("_bot_vua_hoi") or ()))
        if hinh_thuc:   # SRS-5.1zzzzzzz218: "Em cho dùm anh 2-3 cái hình tượng trong bản tin đi" từng thành ô hinh_anh
            log.warning("Bỏ ô %s: %s", k, hinh_thuc)
            conv.bo_luot.append((k, v, bang_chung.get(k) if isinstance(bang_chung.get(k), str) else None, hinh_thuc))
            return None
        cum_pl = f"{v} {bang_chung.get(k) if isinstance(bang_chung.get(k), str) else ''}"
        if (k in KHOA_PHAP_LY and k not in (conv.y_luot.get("_bot_vua_hoi") or ()) and conv.prop.fields.get(k) != v
                and not _co_dau_hieu_phap_ly(cum_pl)
                and _ai_dong_y(_HOI_O_PHAP_LY, cum_pl, conv) is False):
            # SRS-5.1zzzzzzz530 (kịch bản E 20/11): "chính chủ nha" vào ô phap_ly_so_do. Từ khoá giấy tờ chỉ xác nhận nhanh; không có thì AI đọc
            # nghĩa quyết (luật CLAUDE.md §4.8) — AI nói không phải giấy tờ mới bỏ ô; khách đáp câu bot vừa hỏi đúng ô đó thì không hỏi.
            log.warning("Bỏ ô %s: AI xác nhận cụm không nói về giấy tờ", k)
            conv.bo_luot.append((k, v, bang_chung.get(k) if isinstance(bang_chung.get(k), str) else None, "ô pháp lý mà cụm không nói về giấy tờ"))
            return None
        if k == "gia" and _GIA_CHUA_RO_RE.search(str(v)):   # SRS-5.1zzzzzzz516: "6.x tỷ" từng vào tiêu đề bản tin (bắn thử 16/11)
            log.warning("Bỏ ô gia: số lẻ chưa rõ")
            conv.bo_luot.append((k, v, None, "giá chưa rõ số lẻ (kiểu \"6.x\") — hỏi con số chính xác"))
            return None
        bc = bang_chung.get(k) if isinstance(bang_chung.get(k), str) else None
        # Bằng chứng = cụm AI trích; model không phải lượt nào cũng trích (bắn thử 19/10: bỏ mất "diện tích sàn 170m²") nên
        # thiếu cụm thì kiểm chính giá trị ô — vẫn phải nằm trong lời KHÁCH, nên câu bot tự hỏi không lọt.
        co_bc = any(_trich_dan_khop(x, loi) or (k in _O_SO_DO and _so_khop(x, v, loi)) for x in (bc, v))
        if co_bc and (k in _O_GHEP or _trich_dan_khop(v, loi) or _gia_tri_chong_do(k, v, loi)):
            return v
        if co_bc and bc and _trich_dan_khop(bc, loi) and k in (conv.y_luot.get("_bot_vua_hoi") or ()):
            # SRS-5.1zzzzzzz438: khách ĐÁP câu bot vừa hỏi ô này ("3 anh em đồng ý ký bán chưa?" — "ok"): giá trị là nghĩa câu đáp đọc cùng câu
            # hỏi (AI đọc), cụm khách đáp là bằng chứng. Bắn thử 12/11: ghi nguyên cụm thì ô thành "ok", đọc lại không biết đáp câu gì.
            return v
        if co_bc and bc and _trich_dan_khop(bc, loi) and (k not in _O_SO_DO or _so_khop(bc, bc, loi)):
            log.warning("Ô %s: giá trị AI có ý khách không nói — ghi nguyên cụm khách", k)   # không in giá trị (dữ liệu khách)
            return bc.strip()
        log.warning("Bỏ ô %s: không có bằng chứng trong lời khách", k)
        conv.bo_luot.append((k, v, bc, "không có bằng chứng — cụm AI trích và giá trị đều không nằm trong lời khách"))
        return None

    @staticmethod
    def _co_cum_can_khac(conv: "Conversation", trich) -> bool:
        """Cụm AI trích cho thấy khách nói một căn KHÁC căn đang khai có nằm nguyên trong lời khách lượt này không (SRS-5.1zzzzzzz268)."""
        if not (isinstance(trich, str) and trich.strip()):
            return False
        cuoi = next((t.content for t in reversed(conv.history) if t.role == "user"), "")
        return _trich_dan_khop(trich, cuoi) or _trich_dan_khop(trich, conv.loi_khach_luot)

    def _duong_chu_khach(self, conv: "Conversation", v: str) -> str:
        """SRS-5.1zzzzzzz273 (bắn thử ban-thu-kiem J 29/10): khách gõ "ma lo", AI ghi ô duong "Mã Lò" — tự thêm dấu nên luật "khách gõ đúng dấu
        thì nhận" (SRS-270) bắt nhầm. Chữ khách gõ khớp NHIỀU đường trong kho thì ô giữ đúng chữ khách gõ; biết khu (khách nói quận / gõ
        đúng dấu) mới thành tên kho — không hỏi khách (SRS-5.1zzzzzzz366). Không nhập nhằng → giữ giá trị AI (bước chuẩn hoá theo kho lo dấu)."""
        if self._dia_danh is None or not hasattr(self._dia_danh, "ung_vien_duong"):
            return v
        loi = unicodedata.normalize("NFC", conv.loi_khach_luot or "")
        kd, vk = bo_dau(loi), bo_dau(v).strip()
        i = kd.find(vk) if vk and len(kd) == len(loi) else -1
        if i < 0:
            return v
        goc = loi[i:i + len(vk)]
        if goc.lower() == v.lower():
            return v
        try:
            nhap_nhang = bool(self._dia_danh.ung_vien_duong(goc, conv.prop.fields.get("quan")))
        except Exception as e:  # noqa: BLE001
            log.warning("ung_vien_duong lỗi: %s", e)
            return v
        if nhap_nhang:
            log.warning("Ô duong: giữ chữ khách gõ (tên khớp nhiều đường), không nhận dấu AI tự thêm")
        return goc if nhap_nhang else v

    def _loc_o_tin(self, conv: "Conversation", fields: dict, bang_chung: dict | None = None) -> dict[str, str]:
        """MỘT cổng cho mọi đường AI ghi ô tin từ lời chat (lượt lập thao tác, đọc lại căn mới tách ra) — SRS-5.1zzzzzzz73/86."""
        bc = bang_chung if isinstance(bang_chung, dict) else {}
        out: dict[str, str] = {}
        uu_the = self._loc_uu_the(conv, (fields or {}).get("uu_the"))
        for k, v in (fields or {}).items():
            if k != "uu_the" and isinstance(v, str) and v.strip():
                g = self._gia_tri_ghi(conv, k, v, bc)
                if g and k == "duong":
                    g = self._duong_chu_khach(conv, g)
                if g:
                    out[k] = g
                    if isinstance(bc.get(k), str) and bc[k].strip():
                        conv.bc_luot[k] = bc[k].strip()   # cụm khách nói làm căn cứ — tin phụ chế độ test trích lại
        out = self._mot_cum_mot_o(conv, out)
        if uu_the:
            out["uu_the"] = uu_the
        return out

    @staticmethod
    def _loc_uu_the(conv: "Conversation", raw) -> str:
        """Ô `uu_the` (SRS-5.1zzzzzzz205): AI trả MẢNG cụm ngắn khách tự nói; chỉ giữ cụm nằm NGUYÊN trong lời khách lượt này (cùng cổng bằng
        chứng của mọi ô, `_trich_dan_khop`), nối bằng " · ". Cụm AI tự suy bị bỏ và ghi sổ `bo_luot`."""
        ds = raw if isinstance(raw, list) else ([raw] if isinstance(raw, str) else [])
        giu: list[str] = []
        for x in ds:
            if not (isinstance(x, str) and x.strip()):
                continue
            if _trich_dan_khop(x, conv.loi_khach_luot):
                giu.append(x.strip())
            else:
                log.warning("Bỏ cụm ưu thế: không nằm trong lời khách")
                conv.bo_luot.append(("uu_the", x, None, "cụm ưu thế không nằm nguyên trong lời khách"))
        return " · ".join(dict.fromkeys(giu))

    @staticmethod
    def _mot_cum_mot_o(conv: "Conversation", out: dict[str, str]) -> dict[str, str]:
        """Ô tin không tự mâu thuẫn (SRS-5.1zzzzzzz87, chat chị N. 20/10). Không đọc ý — chỉ so chữ / số đã ghi:
        (1) cùng một giá trị (≥ 2 từ) vào hai ô → giữ ô đứng trước trong bộ ô của loại BĐS (schema), bỏ ô kia: "Garege trong nhà" vào
        cả `tien_ich_phong` lẫn `dien_tich_trang_thiet_bi`, "SHR Hoàn Công Đầy Đủ" vào cả `phap_ly` lẫn `phap_ly_hoan_cong`;
        (2) bề ngang mặt tiền lớn hơn cả hai chiều của kích thước lô là không thể → bỏ `mat_tien` ("Trương Đình Hội • MT 20 mét" là
        đường rộng 20m, lô 4x11)."""
        thu_tu = conv.prop.expected_fields()
        hang = lambda o: thu_tu.index(o) if o in thu_tu else len(thu_tu)
        gon = lambda x: " ".join(bo_dau(x).lower().split())
        da_co = {gon(v): k for k, v in conv.prop.fields.items() if isinstance(v, str) and not k.startswith("_")}
        nhom: dict[str, list[str]] = {}
        for k, v in out.items():
            if k not in _O_PHAN_LOAI and k not in _O_GHEP and len(_tu(v)) >= 2:
                nhom.setdefault(gon(v), []).append(k)
        for cum_o, ks in nhom.items():
            giu = da_co.get(cum_o) if da_co.get(cum_o) not in (None, *ks) else min(ks, key=hang)
            for k in ks:
                if k != giu:
                    log.warning("Bỏ ô %s: cùng cụm khách đã vào ô %s", k, giu)
                    conv.bo_luot.append((k, out.get(k), None, f"cùng cụm đã vào ô {giu}"))
                    out.pop(k, None)
        # Kích thước lô có thể nằm ở ô kích thước hoặc ở ô diện tích đất dạng "4 x 11m" (bắn thử KB5 21/10, SRS-5.1zzzzzzz93).
        kt = _hai_chieu_lo(out) or _hai_chieu_lo(conv.prop.fields)
        mt = out.get("mat_tien")
        so_mt, so_kt = [float(x) for x in _so_trong(mt)], [float(x) for x in _so_trong(kt)]
        if so_mt and so_kt and min(so_mt) > max(so_kt):
            log.warning("Bỏ ô mat_tien: lớn hơn cả hai chiều kích thước lô")
            conv.bo_luot.append(("mat_tien", out.get("mat_tien"), None, "bề ngang lớn hơn cả hai chiều kích thước lô"))
            out.pop("mat_tien", None)
        # (3) Giá trị dạng kích thước ("5x10", "50m²") ở ô KHÔNG phải kích thước / diện tích → bỏ (SRS-5.1zzzzzzz132): lưới (1) chỉ bắt
        # cụm ≥ 2 từ nên "5x10" vào cả `kich_thuoc` lẫn `dien_tich_trang_thiet_bi` lọt (bắn thử 22/10).
        for k in [k for k in out if k not in _O_KICH_THUOC and k not in _O_PHAN_LOAI and _la_kich_thuoc(out[k])]:
            log.warning("Bỏ ô %s: giá trị dạng kích thước, không phải ô kích thước / diện tích", k)
            conv.bo_luot.append((k, out.get(k), None, "giá trị dạng kích thước (AxB / NNm²) chỉ thuộc ô kích thước / diện tích"))
            out.pop(k, None)
        # (4) Tiền thuê là dữ kiện của căn chỉ khi nhà ĐANG có người thuê (SRS-5.1zzzzzzz516, bắn thử 16/11: "hồi trước anh cho thuê 60 triệu"
        # thành "đang cho thuê 60 triệu/tháng" trong bản tin). So ô phân loại AI đã ghi, không đọc lời khách.
        if out.get("thu_nhap_thue") and (out.get("co_hdt") or conv.prop.fields.get("co_hdt")) != "co":
            log.warning("Bỏ ô thu_nhap_thue: chưa có co_hdt = co")
            conv.bo_luot.append(("thu_nhap_thue", out.get("thu_nhap_thue"), None,
                                 "tiền thuê chỉ ghi khi nhà đang có người thuê (co_hdt = co cùng lượt); thuê đã qua thì đưa vào uu_the bằng nguyên lời khách"))
            out.pop("thu_nhap_thue", None)
        return out

    def _extract_fields(self, conv: Conversation) -> dict[str, str]:
        """Fields-only extraction of the ACTIVE listing's clean history slice (used when a new
        căn is split off, so its data is read fresh from just its own messages)."""
        data = self._provider.extract(EXTRACTION_SYSTEM, conv.messages(), extraction_schema())
        return {k: v for k, v in data.items() if isinstance(v, str)}

    def _chua_ro_can(self, conv: Conversation, op: dict) -> list[str] | None:
        """Cổng đổi trạng thái (SRS-5.1zzzzzzz310, cổng nguyên văn cho việc ẩn / đổi tin): rổ có từ 2 căn thì `trich_dan_can` phải nằm nguyên
        trong lời khách lượt này và chỉ ra đúng một căn (cùng căn với `target` nếu có). Không đạt → nhãn các căn để hỏi lại; đạt / rổ một căn → None."""
        that = [li for li in conv.listings if not self._is_stub_listing(li)]
        if len(that) < 2:
            return None
        trich = str(op.get("trich_dan_can") or "").strip()
        if trich and _trich_dan_khop(trich, conv.loi_khach_luot):
            tg = self._op_targets(op)
            li = self._match_listing(conv, trich)
            # Mỗi căn đích phải do chính cụm khách chỉ ra ("căn 42 với 41" → 42 và 41); không có đích thì cụm tự chỉ ra một căn.
            if (tg and all(self._match_listing(conv, t) is not None and (_trich_dan_khop(t, trich) or self._match_listing(conv, t) is li)
                           for t in tg)) or (not tg and li is not None):
                return None
        return [x.label() for x in that]

    @staticmethod
    def _op_targets(op: dict) -> list[str]:
        raw = list(op.get("targets") or [])
        single = op.get("target")
        if single:
            raw = [single] + [t for t in raw if t != single]
        return list(dict.fromkeys(
            str(t).strip() for t in raw if isinstance(t, (str, int)) and str(t).strip()
        ))

    def _resolve_targets(self, conv: Conversation, targets: list[str]) -> list[Listing]:
        out: list[Listing] = []
        seen: set[str] = set()
        for t in targets:
            li = self._match_listing(conv, t)
            if li is not None and li.listing_id not in seen:
                seen.add(li.listing_id)
                out.append(li)
        return out

    def _apply_operation(self, conv: Conversation, op: dict, changed: set[str],
                         receipts: list[tuple]) -> None:
        kind = op.get("op")
        targets = self._op_targets(op)
        fields = op.get("fields") if isinstance(op.get("fields"), dict) else {}

        bang_chung = op.get("bang_chung") if isinstance(op.get("bang_chung"), dict) else {}

        def _data(exclude_code: bool = False) -> dict[str, str]:
            return self._loc_o_tin(conv, {k: v for k, v in fields.items() if not (exclude_code and k == "ma_so_can")}, bang_chung)

        # SRS-5.1zzzzzzz485: cho thuê là ô của căn trong thao tác này; SRS-5.1zzzzzzz555 (audit chat Zalo P1-11): false (khách nói rõ để bán) cũng ghi
        thue = op.get("is_rental") if isinstance(op.get("is_rental"), bool) and kind in ("update", "add") else None
        if thue is False and not _trich_dan_khop(bang_chung.get("is_rental"), conv.loi_khach_luot):
            thue = None   # false chỉ khi có cụm khách nói rõ để bán — model yếu hay điền false mặc định, không được lật tin cho thuê

        def _ghi(li, data: dict[str, str]) -> set[str]:
            if thue is not None:
                li.prop.is_rental = thue
            return li.prop.update(data)

        if kind == "an_anh":   # SRS-5.1zzzzzzz425: chủ đồng ý ẩn tấm ảnh LQC xin — ẩn trên web (không xoá file), ảnh ẩn không tính điểm
            ok = False
            req = getattr(self._convstore, "_request", None)
            if req is not None:
                try:
                    ok = req("POST", "rpc/an_anh_tin", {"p_listing_id": op.get("listing_uuid"), "p_storage_path": op.get("path")}) is True
                except Exception as e:  # noqa: BLE001
                    log.warning("an_anh_tin lỗi: %s", type(e).__name__)
            ten = str(op.get("path") or "").rsplit("/", 1)[-1]
            for li in conv.listings:
                for r in li.media or []:
                    if ok and ten and (r.get("filename") == ten or str(r.get("path") or "").endswith(ten)):
                        r["an"] = "1"
            receipts.append(("an_anh", ok))
            return
        # "xóa/bỏ/chỉ giữ" NEVER delete — they move listings to 'không rao' (hidden, kept).
        if kind == "clear":
            n = self._unlist_listings(conv, keep=[], drop=[], clear=True)
            receipts.append(("clear", n))
            return
        if kind == "keep_only":
            self._unlist_listings(conv, keep=targets, drop=[])
            receipts.append(("keep_only", targets, self._rao_count(conv)))
            return
        if kind == "remove":
            self._unlist_listings(conv, keep=[], drop=targets)
            receipts.append(("remove", targets, self._rao_count(conv)))
            return
        if kind == "add":
            # Theo bản anh Luận (SRS-5.1zzzzzzz51): tin "add" của lượt AI lập thao tác LÀ quyết định mở căn mới — không đoán
            # lại bằng từ khoá trên lời khách. Bản 16/10 đọc lại tin khách bằng regex ("ok|chuẩn|duyệt…" = duyệt tin, chỉ
            # "căn nữa|thêm căn…" mới là căn mới): "ok, còn nhà ở Q3 nữa" khớp "ok" nên nhà Q3 ĐÈ lên căn cũ. Duyệt bản nháp
            # đã có đường riêng (duyet_ban_nhap, kiểm trích dẫn) và OPERATIONS_SYSTEM cấm "add" khi khách chỉ duyệt tin.
            # Multiple units of the SAME model ("2 căn 42 và 41") → one listing per mã số căn
            # (an existing code UPDATES, never duplicates). A single add starts a fresh listing
            # (filling the empty starter first) so its fields don't bleed onto the previous căn.
            if len(targets) >= 2:
                changed.update(self._fan_out_units(conv, _data(exclude_code=True), targets, thue))
            elif self._listing_empty(conv.active):
                # First căn / empty starter — no previous căn to bleed from; use the plan fields.
                data = _data()
                if targets:
                    data["ma_so_can"] = targets[0]
                changed.update(_ghi(conv.active, data))
            elif not changed and not self._co_cum_can_khac(conv, op.get("can_khac_trich")):
                # SRS-5.1zzzzzzz308 (bắn thử ban-thu-nhieu-can 30/10: "anh có 2 căn: căn 1 … căn 2 …" → kế hoạch [update căn 1, add căn 2] mà add
                # thiếu cụm trích → căn 2 đè lên căn 1, DB một tin): thao tác trước TRONG CÙNG lượt đã ghi căn đang khai thì "add" sau đó là căn
                # khác — không cần cụm trích. Ca SRS-268 (chỉ một "add" đứng riêng) vẫn giữ lưới.
                # SRS-5.1zzzzzzz268 (bắn thử ban-thu-kiem E): khách kho xưởng chỉ nói thêm "Sổ đỏ riêng, đất SKC 50 năm", AI lập thao
                # tác trả "add" → căn mới rỗng, bản nháp không ra, bot hỏi lại vị trí. "add" mở căn mới phải kèm cụm khách nói căn KHÁC
                # (AI đọc nghĩa, code chỉ kiểm cụm nằm trong lời khách); không có thì đó là thông tin của căn đang khai.
                log.warning("Thao tác add không kèm cụm khách nói căn khác — ghi vào căn đang khai")
                changed.update(_ghi(conv.active, _data()))
                return
            else:
                # A genuinely NEW căn alongside existing ones: open a fresh listing pointed at
                # the describing message and RE-READ its fields from that clean slice, so nothing
                # bleeds from the previous căn.
                li = conv.new_listing()
                li.history_start = max(0, len(conv.history) - 1)
                # SRS-5.1zzzzzzz308 (thử CLI 30/10: "anh có 2 căn: căn 1 … Bùi Minh Trực 5 tỷ, căn 2 … Phạm Hùng 12 tỷ" → hai căn đều mang dữ
                # liệu Bùi Minh Trực, căn Phạm Hùng mất): đọc lại cả tin nhắn chứa HAI căn thì lấy nhầm căn đầu. Ô AI đã bóc RIÊNG cho căn mới
                # trong thao tác "add" là nguồn (cùng cổng bằng chứng); chỉ đọc lại khi thao tác không kèm ô nào.
                data = _data() if fields else self._loc_o_tin(conv, self._extract_fields(conv))   # cùng cổng bằng chứng (SRS-5.1zzzzzzz86)
                if targets:
                    data["ma_so_can"] = targets[0]
                changed.update(_ghi(li, data))
            receipts.append(("add", targets))
            return
        if kind == "set_status":
            chua_ro = self._chua_ro_can(conv, op)
            if chua_ro:
                # SRS-5.1zzzzzzz310: rổ từ 2 căn mà cụm khách không chỉ ra đúng một căn → KHÔNG đổi ("căn đó bán rồi" khi rổ ≥ 2 căn →
                # không đoán căn); lời trả lời hỏi lại căn nào.
                log.warning("Không đổi trạng thái: lời khách chưa chỉ ra căn nào trong rổ %d căn", len(chua_ro))
                conv.y_luot["chua_ro_can"] = chua_ro
                return
            if not targets and op.get("trich_dan_can") and len(conv.listings) > 1:
                targets = [str(op["trich_dan_can"])]   # cụm khách chỉ căn (đã qua cổng) là đích — không rơi về căn đang nói
            status = STATUS_MAP.get(op.get("status") or "")
            listings = self._resolve_targets(conv, targets) if targets else []
            if listings:  # the referenced căn(s) exist → mark each and switch context to them
                for li in listings:
                    if status:
                        li.dat_trang_thai(status)
                    changed.update(li.prop.update(_data(exclude_code=True)))
                conv.active_listing_id = listings[-1].listing_id
            else:  # no/unknown target → the active (only) căn; adopt the code if one was named
                if status:
                    conv.active.dat_trang_thai(status)
                data = _data()
                if targets:
                    data.setdefault("ma_so_can", targets[0])
                changed.update(conv.active.prop.update(data))
            receipts.append(("set_status", status, listings or [conv.active]))
            return
        # kind == "update" (or unknown → treat as a plain data update). A resolvable target
        # edits that existing căn; an UNresolved target names THIS căn (adopt the code); no
        # target = the seller is building the active căn.
        if targets:
            listings = self._resolve_targets(conv, targets)
            if listings:
                for li in listings:
                    changed.update(_ghi(li, _data(exclude_code=True)))
                conv.active_listing_id = listings[-1].listing_id
            elif lac := self._dich_lac(conv, targets, fields):
                conv.y_luot["chua_ro_can"] = lac
            else:
                data = _data()
                data.setdefault("ma_so_can", targets[0])
                changed.update(_ghi(conv.active, data))
        else:
            changed.update(_ghi(conv.active, _data()))

    @staticmethod
    def _basket_size(conv: Conversation) -> int:
        """How many REAL (non-empty) căn are in the basket right now (any status)."""
        return sum(1 for li in conv.listings if (li.prop.fields.get("ma_so_can")
                                                 or li.prop.fields.get("dia_chi")
                                                 or li.prop.completeness() > 0))

    @staticmethod
    def _rao_count(conv: Conversation) -> int:
        """How many căn are CURRENTLY being advertised (status not 'không rao'/'thôi đăng ký'/
        'đã bán'/'đã cho thuê'). The unlisted ones are kept, just hidden from the active rao."""
        hidden = {KHONG_RAO, THOI_DANG_KY, "đã bán", "đã cho thuê"}
        return sum(1 for li in conv.listings
                   if li.status not in hidden and not Engine._listing_empty(li))

    def _receipt_reply(self, conv: Conversation, receipts: list[tuple]) -> str | None:
        """Build the reply for an unlist op DIRECTLY from the real post-action state — so the
        words can never disagree with the deed. These ops NEVER delete: they move listings to
        'không rao' (hidden, kept). Non-destructive ops return None → normal persona reply."""
        kinds = {r[0] for r in receipts}
        if "an_anh" in kinds:   # SRS-5.1zzzzzzz425
            return self._cau_khach(conv, "da_an_anh" if all(r[1] for r in receipts if r[0] == "an_anh") else "an_anh_hut")
        if "confirm_destructive" in kinds:  # ask BEFORE changing anything
            what = next((r[1] for r in receipts if r[0] == "confirm_destructive"), "đổi trạng thái rao")
            return self._cau_khach(conv, "xac_nhan_an", viec=what)   # câu mẫu sửa ở CRM (SRS-5.1zzzzzzz110)
        if "clear" in kinds:
            return self._cau_khach(conv, "da_an_het")
        if kinds & {"remove", "keep_only"}:
            return self._cau_khach(conv, "da_an_bot", n=self._rao_count(conv))
        return None

    def _fan_out_units(self, conv: Conversation, shared: dict[str, str], codes: list[str], thue: bool | None = None) -> list[str]:
        """One listing per unit code, all sharing `shared` (du_an, unit_type, giá...). A code
        that ALREADY exists in the basket UPDATES that căn (one seller can't list the same căn
        twice); a new code fills the empty starter first, then a fresh listing. New units point
        their history slice at the describing message so the reply has context."""
        names: set[str] = set()
        start = max(0, len(conv.history) - 1)  # the message that named all the codes
        du_an = shared.get("du_an")
        for code in codes:
            existing = self._listing_by_code(conv, code, du_an)
            target = existing
            if target is None:
                target = conv.active if self._listing_empty(conv.active) else conv.new_listing()
                target.history_start = start
            if thue is not None:
                target.prop.is_rental = thue
            names.update(target.prop.update({**shared, "ma_so_can": code}))
        return sorted(names)

    def _timeliness(self, conv: Conversation, now: float) -> float:
        """Map seller response latency to [0, 1]. Fresh conversations start at 1.0."""
        if conv.last_ai_at is None:
            return 1.0
        elapsed_hours = (now - conv.last_ai_at) / 3600.0
        if elapsed_hours <= 1:
            return 1.0
        if elapsed_hours >= 120:  # 5 days = Keep-Alive threshold (SRD §VI)
            return 0.0
        return max(0.0, 1.0 - elapsed_hours / 120.0)
