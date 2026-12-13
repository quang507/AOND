"""FastAPI app — Webhook and Bridge endpoint for AI Ơi Nhà Đất (AOND).
Serves:
  - GET  /health: health check
  - POST /message: native AOND API
  - POST /chat-reply: full compatibility endpoint with Zalo Bridge (zca-js) from Nhadat.cc
  - POST /trigger-followup/{user_key}: test/trigger immediate inactivity follow-up
Run: uvicorn aioi.server:app --reload --port 8795
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from datetime import datetime, timezone

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import cau_mau
from . import ket_noi
from . import khoa_noi_bo
from . import phap_ly
from .anh_du_an import anh_gui_kem
from .anh_can import anh_can_gui_kem
from .config import load_settings
from .delivery import chunk_reply, tach_tin_ban_tin
from .sticker import STICKER_TRUNG_TINH, doc_sticker
from .drive import khoa_drive, make_folder_namer, make_resolver
from .dia_danh import TraDiaDanh
from .giao_lo import dia_ban_tu_nga_tu
from .han_muc import HanMuc
from .engine import MAX_SEND_BYTES, Engine, SqliteConversationStore, cho_duyet_ban_nhap
from .fetch import FetchError
from .followup import SAU_DANG_NHAC_GIAY, con_xin_anh_sau_dang, followup_manager
from .llm import build_provider
from .projects import SqliteProjectStore, SupabaseProjectStore
from .kho_anh import SupabaseMediaStore
from .kho_tep import LocalDirectoryMediaStore, MediaStore
from .so_token import SoToken
from . import lenh_zalo
from .supabase_sync import sync_to_supabase_async
from .voice import is_audio_file, transcribe_voice_url

log = logging.getLogger("aioi.server")
_co_khoa_drive = False  # /health báo có khoá Drive hay không (không bao giờ in giá trị khoá)


def _kho_du_an(settings):
    """Kho dự án một nguồn (SRS-5.1zzzzzzz249): `projects` + phần học thêm `du_an_kien_thuc` khi có service_role; không có thì SQLite (chạy thử
    trên máy). Lượt chép SQLite cũ → Supabase mỗi lần khởi động (19/10) đã bỏ: dữ liệu đã chép xong, lượt chép chỉ còn đẻ dòng trùng."""
    sqlite = SqliteProjectStore(settings.db_path)
    if not settings.supabase_service_role_key:
        return sqlite
    kho = SupabaseProjectStore(settings.supabase_url, settings.supabase_service_role_key)
    try:
        kho._muc_luc()   # bảng có, mạng tới được
    except Exception as e:  # noqa: BLE001 — bảng chưa có / mạng lỗi: chạy tiếp bằng SQLite, không câm bot
        log.warning("Kho dự án Supabase chưa dùng được (%s) — dùng SQLite", e)
        return sqlite
    return kho


def _init_engine() -> Engine:
    settings = load_settings()
    provider = build_provider(settings)

    # Ảnh / tài liệu: Supabase Storage khi có service_role (bản chạy thật — web đọc listing_media); không có thì thư mục trên
    # máy cho chạy thử. SharePoint đã bỏ (SRS-5.1zzzzzzz56).
    media_store: MediaStore
    if settings.supabase_service_role_key:
        media_store = SupabaseMediaStore(settings.supabase_url, settings.supabase_service_role_key)
    else:
        media_store = LocalDirectoryMediaStore("kho_tep_thu")

    sqlite_store = SqliteConversationStore(settings.db_path)
    if settings.supabase_service_role_key:
        from .supabase_store import SupabaseConversationStore
        conv_store = SupabaseConversationStore(
            url=settings.supabase_url,
            key=settings.supabase_service_role_key,
            fallback_store=sqlite_store,
        )
        log.info("Initialized SupabaseConversationStore (Single Source of Truth) at %s", settings.supabase_url)
        cau_mau.dang_ky(conv_store.cau_mau_tu_kho)   # câu mẫu chủ dự án sửa ở CRM (SRS-5.1zzzzzzz106)
        phap_ly.dang_ky(conv_store.phap_ly_tu_kho)   # kho pháp lý admin sửa trên DB (SRS-5.1zzzzzzz176)
    else:
        conv_store = sqlite_store
        log.info("Initialized local SqliteConversationStore at %s", settings.db_path)

    global _co_khoa_drive
    khoa = khoa_drive(settings.google_api_key, settings.supabase_url, settings.supabase_service_role_key)
    _co_khoa_drive = bool(khoa)
    return Engine(
        provider,
        resolver=make_resolver(khoa),
        folder_namer=make_folder_namer(khoa),
        project_store=_kho_du_an(settings),
        conversation_store=conv_store,
        media_store=media_store,
        max_photos_per_listing=settings.max_photos_per_listing,
        nga_tu_resolver=dia_ban_tu_nga_tu,
        dia_danh=TraDiaDanh.tu_cau_hinh(settings.supabase_url, settings.supabase_service_role_key, settings.gemini_api_keys),
    )


_settings = load_settings()
_engine = _init_engine()
# Sổ lỗi cho sự cố ngoài lượt gọi model (SRS-5.1zzzzzzz76: tin thoại không chép được chỉ nằm ở journal, CRM không thấy).
_so_loi = SoToken.tu_cau_hinh(_settings.supabase_url, _settings.supabase_service_role_key)
# Trần lượt trả lời mỗi người + cả ngày (SRS-5.1zzzzzzz53) — chặn TRƯỚC mọi lượt gọi model / Whisper.
_han_muc = HanMuc.tu_cau_hinh(_settings.supabase_url, _settings.supabase_service_role_key)

# SRS-5.1zzzzzzz400 (audit N3): tắt /docs, /redoc, /openapi.json — lõi chỉ phục vụ bridge, không cần trang tự mô tả.
app = FastAPI(title="AI Ơi Nhà Đất (AOND) API", version="0.2.0", docs_url=None, redoc_url=None, openapi_url=None)

# Đường không cần khoá: chỉ /health (trien-khai-146.sh chờ nó, không lộ gì ngoài tên model).
_DUONG_MO = frozenset({"/health"})


@app.middleware("http")
async def _gac_khoa_noi_bo(request: Request, call_next):
    """SRS-5.1zzzzzzz400 (audit N3): mọi đường trừ /health cần header `x-noi-bo-key` khớp `AIOI_NOI_BO_KEY` — /chat-reply, /message,
    /reset/{id}, /trigger-followup (SRS-5.1zzzzzzz506 gỡ /reset-all — đọc `_conn` SQLite, lỗi với kho Supabase; xoá hàng loạt là nút XOA HET ở /admin). Tiến trình khác trên máy 146 không còn đọc rổ hàng, giả lệnh admin hay xoá khách."""
    if request.url.path in _DUONG_MO:
        return await call_next(request)
    ma = khoa_noi_bo.kiem(request.headers.get(khoa_noi_bo.TEN_HEADER))
    if ma == 503:
        log.error("Lõi chưa đặt %s — từ chối %s", khoa_noi_bo.ENV, request.url.path)
        return JSONResponse({"detail": f"lõi chưa đặt {khoa_noi_bo.ENV}"}, status_code=503)
    if ma:
        return JSONResponse({"detail": "sai khoá nội bộ"}, status_code=401)
    return await call_next(request)


class IncomingMessage(BaseModel):
    user_key: str        # Zalo user id (sender)
    text: str = ""       # message text (or links / commands)
    audio_url: str | None = None


class Reply(BaseModel):
    assistant_name: str
    reply: str
    captured: list[str]
    next_field: str | None
    property_score: float
    user_score: float
    tier: str
    completeness: float


# Zalo Bridge zca-js compatible models
class ZaloBridgePayload(BaseModel):
    external_user_id: str = ""
    sender_name: str | None = None
    user_name: str | None = None
    text: str = ""
    image_urls: list[str] = []
    image_url: str | None = None
    file_url: str | None = None
    file_name: str | None = None
    sticker_url: str | None = None      # link ảnh sticker (bridge, zca-js getStickersDetail) — SRS-5.1zzzzzzz122
    sticker_text: str | None = None     # nhãn chữ Zalo gắn cho sticker (có thể trống)
    quote_text: str | None = None       # nội dung tin khách bấm "Trả lời" trên Zalo (zca-js `quote.msg`) — SRS-5.1zzzzzzz270
    gioi_tinh: str | None = None        # "nam" / "nu" theo hồ sơ Zalo (bridge) — chỉ gợi ý xưng hô khi khách chưa tự xưng (SRS-5.1zzzzzzz163)
    so_nhan: str | None = None          # số Zalo khách nhắn tới: "ky_gui" / "tu_van" (SRS-5.1zzzzzzz210); bridge cũ không gửi = giữ nguyên
    msg_id: str | None = None
    channel: str | None = None
    mark_sent: str | None = None
    sent_bubbles: int | None = None
    done: bool | None = None
    human_note: bool | None = None      # bridge: tin ĐI RA từ acc clone không phải bot gửi = admin gõ tay → bot nhường sân (SRS-5.1zzzzzzz216)
    su_kien: str | None = None          # loại sự kiện Zalo: "reaction" = khách thả cảm xúc lên một tin (SRS-5.1zzzzzzz364); trống = tin nhắn
    chi_ghi_crm: bool | None = None     # bridge: khách đang bị trần lượt (bot↔bot) — chỉ ghi CRM, không trả lời (SRS-5.1zzzzzzz545)


class ZaloBridgeResponse(BaseModel):
    reply: str
    replies: list[str]
    nhip_go: list[int]
    assistant_name: str
    captured: list[str]
    next_field: str | None
    property_score: float
    user_score: float
    tier: str
    completeness: float
    # Ảnh dự án khách vừa nhắc tên (anh_du_an.py) — bridge tải về và gửi sau các bong bóng chữ (FR-143).
    photos: list[str] = []
    # Bridge thả tim (zca-js addReaction) lên tin khách vừa nhắn — lời chào / duyệt tin / "ok" / vừa cho địa chỉ (SRS-5.1zzzzzzz163).
    tha_tim: bool = False
    # FR-162 / SRS-5.1zzzzzzz529: cùng msg_id giao lần hai (bridge gửi lại khi quá 90 s) — xem `_SO_MSG`.
    in_flight: bool = False
    replayed: bool = False
    already_sent: bool = False


def _dat_goi_y_xung_ho(user_key: str, gioi_tinh: str | None) -> None:
    """Giới tính trên hồ sơ Zalo → gợi ý gọi khách "anh" / "chị" từ câu chào đầu (SRS-5.1zzzzzzz163). Chỉ gợi ý: khách tự xưng thì lời khách
    thắng (`_detect_customer_pronoun`). Tắt bằng env XUNG_HO_THEO_ZALO=tat. Không biết giới tính thì xoá gợi ý (khách đổi hồ sơ)."""
    if os.environ.get("XUNG_HO_THEO_ZALO", "").strip().lower() == "tat":
        return
    _engine.conversation(user_key).xung_ho_goi_y = {"nam": "anh", "nu": "chi"}.get((gioi_tinh or "").strip().lower())


def _dat_so_nhan(user_key: str, so_nhan: str | None) -> None:
    """Số Zalo khách vừa nhắn tới (SRS-5.1zzzzzzz210) → vai mặc định của lượt mơ hồ + số gửi tin chủ động. Không có (bridge bản cũ) thì giữ."""
    if so_nhan is None:
        return
    from .engine import SO_TU_VAN
    _engine.conversation(user_key).so_nhan = SO_TU_VAN if so_nhan.strip().lower() == SO_TU_VAN else ""


@app.get("/health")
def health() -> dict[str, str]:
    return {
        "status": "ok",
        "provider": _settings.effective_provider,
        "chat_model": _settings.chat_model,
        "stt": "groq-whisper" if _settings.groq_api_key else "disabled",
        "drive": "api-key" if _co_khoa_drive else "khong-khoa",
        "dia_danh": ("tat" if not _settings.supabase_service_role_key else "chu+nghia" if _settings.gemini_api_keys else "chu"),
    }


@app.post("/message", response_model=Reply)
def message(msg: IncomingMessage) -> Reply:
    if not _han_muc.cho_phep(msg.user_key):
        return Reply(assistant_name="", reply="", captured=[], next_field=None, property_score=0.0,
                     user_score=0.0, tier="", completeness=0.0)
    incoming_text = msg.text or ""
    if msg.audio_url and is_audio_file(msg.audio_url):
        log.info("Voice note received at /message from %s", msg.user_key)
        transcribed = transcribe_voice_url(
            msg.audio_url,
            groq_api_key=_settings.groq_api_key,
            model=_settings.groq_whisper_model,
        )
        if transcribed:
            incoming_text = f"[Tin nhắn thoại của khách]: \"{transcribed}\""
        else:
            incoming_text = "[Khách gửi tin nhắn thoại nhưng âm thanh bị rè hoặc không nghe rõ tiếng]"

    with _engine.khoa_luot(msg.user_key):   # SRS-5.1zzzzzzz84
        r = _engine.handle(msg.user_key, incoming_text)
    cleaned_reply = r.reply.replace("**", "")

    # Cancel previous follow-up timer for this user and schedule a new 5-minute inactivity follow-up
    followup_manager.cancel_followup(msg.user_key)
    if r.role == "seller" and r.completeness < 1.0:
        followup_manager.schedule_followup(
            user_key=msg.user_key,
            engine=_engine,
            role=r.role,
        )

    sync_to_supabase_async(
        external_user_id=msg.user_key,
        incoming_text=incoming_text,
        bot_reply=cleaned_reply,
        role=r.role,
    )
    return Reply(
        assistant_name=r.assistant_name,
        reply=cleaned_reply,
        captured=r.captured,
        next_field=r.next_field,
        property_score=r.property_score,
        user_score=r.user_score,
        tier=r.tier,
        completeness=r.completeness,
    )


def _cau_theo_khach(uk: str, khoa: str) -> str:
    """Câu mẫu server gửi thẳng khách (giữ chỗ / xin lỗi), gọi theo cách khách xưng như lượt model (SRS-5.1zzzzzzz267). Đọc hội thoại
    hỏng thì "anh/chị" + "em" — câu xin lỗi vẫn phải đi được."""
    try:
        goi, toi = _engine._goi_toi(_engine.conversation(uk))
    except Exception:  # noqa: BLE001
        goi, toi = "anh/chị", "em"
    from .engine import _bo_gach_cheo   # OPEN-62: câu giữ chỗ / xin lỗi cũng không viết "anh/chị" gạch chéo (SRS-5.1zzzzzzz536)
    return _bo_gach_cheo(cau_mau.cau(khoa, goi, toi=toi), goi)
THU_LAI_SAU = 20


def _gui_bridge(user_key: str, text: str, photos: list[str] | None = None, ma: str | None = None) -> dict:
    """Gửi một tin chủ động qua bridge (cùng cổng /send bộ nhắc 5 phút dùng). `photos`: link ảnh https gửi kèm sau chữ (SRS-5.1zzzzzzz151).
    Trả phản hồi của bridge (`anh_da_gui` = số ảnh đã đi). `ma`: khoá chống gửi đúp (SRS-5.1zzzzzzz561) — cùng `ma` trong 2 giờ thì bridge chỉ
    gửi một lần; nơi gọi có gửi lại ở lượt sau (gui_nhac) phải truyền `ma` cố định."""
    import json
    import urllib.request
    import uuid
    from .engine import SO_TU_VAN
    from .followup import BRIDGE_SEND_URL, BRIDGE_SEND_URL_TU_VAN
    # SRS-5.1zzzzzzz210: tin chủ động cho khách (báo căn mới, lượt thử lại) đi đúng số Zalo khách đang nhắn — số tư vấn hay số ký gửi. Tin nhắc
    # người bán (followup.py) và tin nội bộ (bridge kéo escalation-feed) vẫn đi số ký gửi (chủ dự án 26/10).
    url = BRIDGE_SEND_URL_TU_VAN if _engine.conversation(user_key).so_nhan == SO_TU_VAN else BRIDGE_SEND_URL
    goi = {"threadId": user_key, "message": text, "id": ma or uuid.uuid4().hex}
    if photos:
        goi["photos"] = photos
    # Ảnh được tải rồi gửi từng tấm (mỗi tấm tới 15 s) — hạn chờ dài hơn tin chữ thuần.
    req = urllib.request.Request(url, data=json.dumps(goi).encode("utf-8"),
                                 headers={"Content-Type": "application/json", **khoa_noi_bo.dau_gui()})
    for lan in (1, 2):
        try:
            with urllib.request.urlopen(req, timeout=10 + 20 * len(photos or [])) as resp:
                than = resp.read()
            break
        except OSError as e:   # quá giờ chờ: hỏi lại đúng `id` đó — tin đã đi thì bridge báo xong, không gửi lần hai
            if lan == 2 or not isinstance(getattr(e, "reason", e), TimeoutError):
                raise
    try:
        return json.loads(than.decode("utf-8")) or {}
    except ValueError:
        return {}


def _xung_ho_khach(zalo_id: str) -> tuple[str, str | None]:
    """(khách tự xưng gì, tên trợ lý của khách) — engine đã đọc cách xưng theo nghĩa ở các lượt trước; chưa rõ → "unknown" (gọi "anh/chị").
    Tên trợ lý để tin báo căn xưng anh / chị / cô / chú đúng tên khi khách xưng em / cháu (SRS-5.1zzzzzzz214)."""
    from .engine import _detect_customer_pronoun
    try:
        conv = _engine.conversation(zalo_id)
        return _detect_customer_pronoun(conv), conv.assistant.name
    except Exception:  # noqa: BLE001
        return "unknown", None


NHIP_BAO_CAN_MOI_GIAY = float(os.environ.get("NHIP_BAO_CAN_MOI_GIAY", "1.5"))   # nghỉ giữa các tin báo căn: nghe như người nhắn, Zalo giao đúng thứ tự


def _gui_bao_can_moi(zalo_id: str, tin: str, ten: str | None, can: dict, anh: list[str] | None = None) -> bool:
    """Gửi tin báo căn mới qua bridge — SRS-5.1zzzzzzz159: MỖI ĐOẠN (cách nhau dòng trống) là MỘT tin Zalo, nghỉ `NHIP_BAO_CAN_MOI_GIAY` giữa các
    tin; ảnh đi ngay sau tin có link căn. Tin đầu hụt → False (chưa gì tới khách, lượt sau thử lại); các tin sau hụt → dừng nhưng vẫn True (khách
    đã nhận phần đầu, gửi lại là báo đúp). Gửi xong ghi vào lịch sử hội thoại (khách trả lời "căn đó giá sao" bot còn nhớ vừa báo gì) và CRM
    như bộ nhắc 5 phút — đúng những đoạn đã đi."""
    from .bao_can_moi import tach_tin
    from .engine import Turn
    phan = tach_tin(tin) or [tin]
    i_anh = next((i for i, p in enumerate(phan) if f"/nha-dat/{can.get('code')}" in p), len(phan) - 1)
    da_gui: list[str] = []
    from . import che_do_test
    with _engine.khoa_luot(zalo_id):
        nhan = che_do_test.nhan_boa("báo căn mới, câu mẫu")
        if nhan:
            try:
                _gui_bridge(zalo_id, nhan)
            except Exception:  # noqa: BLE001
                pass
        for i, p in enumerate(phan):
            ban_anh = anh if (anh and i == i_anh) else None
            try:
                kq = _gui_bridge(zalo_id, p, ban_anh)
            except Exception as e:  # noqa: BLE001
                log.warning("báo căn mới: bridge hụt ở tin %d/%d (%s)", i + 1, len(phan), type(e).__name__)
                if not da_gui:
                    return False
                break
            da_gui.append(p)
            if ban_anh:
                log.info("báo căn mới %s: bridge gửi %s/%d ảnh", can.get("code"), kq.get("anh_da_gui"), len(ban_anh))
            if i < len(phan) - 1:
                time.sleep(NHIP_BAO_CAN_MOI_GIAY)
        da_noi = "\n\n".join(da_gui)
        try:
            conv = _engine.conversation(zalo_id)
            conv.history.append(Turn(role="assistant", content=da_noi, at=time.time()))
            if _engine._convstore is not None:
                _engine._convstore.save(conv)
        except Exception as e:  # noqa: BLE001
            _so_loi.ghi_loi("bao can moi", f"đã gửi nhưng ghi lịch sử hụt: {type(e).__name__}"[:200])
    sync_to_supabase_async(external_user_id=zalo_id, incoming_text="", bot_reply=da_noi, role="buyer", user_name=ten)
    return True


BAO_CAN_MOI_CHU_KY_GIAY = int(os.environ.get("BAO_CAN_MOI_CHU_KY_GIAY", "600"))

# --- Người thật nói chuyện với khách (SRS-5.1zzzzzzz216) ---------------------------------------------------------------------------
NHUONG_SAN_GIAY = int(os.environ.get("NHUONG_SAN_GIAY", "1800"))   # FR-141: bot nhường sân 30 phút sau khi người thật nhắn


def _duoc_dung_lenh(user_key: str, lenh: str | None) -> bool:
    """SRS-5.1zzzzzzz529 (audit 20/11 P0-4): /quit xoá sạch phiên + MỌI tin của người gõ (kể cả tin đã đăng), /import, /project ghi dữ liệu,
    /state, /listings… lộ trạng thái nội bộ — trước đây mở cho MỌI khách. Nay chỉ: ID thử, admin có Zalo ID trong bảng `admins` (env AIOI_LENH_ZALO_CHO
    gỡ ở SRS-5.1zzzzzzz550 — chưa đặt lần nào). /link vô hại (chỉ bỏ chữ lệnh) nên ai cũng dùng được. Người khác gõ lệnh → tin đi đường
    chat thường."""
    if lenh == "/link":
        return True
    from .engine import _la_id_thu
    if _la_id_thu(user_key):
        return True
    la_nv = getattr(_engine._convstore, "la_nhan_vien", None)
    try:
        return bool(la_nv is not None and la_nv(user_key))
    except Exception:  # noqa: BLE001
        return False


def _dap_rong() -> "ZaloBridgeResponse":
    return ZaloBridgeResponse(reply="", replies=[], nhip_go=[], assistant_name="", captured=[], next_field=None,
                              property_score=0.0, user_score=0.0, tier="", completeness=0.0)


def _dang_nhuong_san(user_key: str) -> bool:
    """Người thật vừa nói trong NHUONG_SAN_GIAY → bot im (như nút giữ, nhưng tự hết). Mốc giữ trong `Conversation.nhuong_san_den` (SQLite)."""
    try:
        return _engine.conversation(user_key).nhuong_san_den > time.time()
    except Exception:  # noqa: BLE001
        return False


def _nguoi_that_noi(user_key: str, text: str, ten: str | None = None, vai: str | None = None, sender: str = "human") -> None:
    """Admin vừa nói với khách (gõ tay trên acc clone, hoặc lõi vừa gửi tin admin soạn ở /admin/tin-nhan): lời đó vào lịch sử lõi như
    một lượt trợ lý (bot quay lại còn biết đã nói gì), vào CRM với sender `human`, huỷ nhắc 5 phút, đặt mốc nhường sân, đánh dấu
    `human_touch_at` để CRM hiện "người thật đã vào"."""
    from .engine import Turn
    bay_gio = time.time()
    # SRS-5.1zzzzzzz555 (audit chat Zalo P1-14): mốc nhường sân đặt NGAY, không chờ khoá lượt — lượt bot đang soạn kiểm mốc trước khi gửi.
    _engine.conversation(user_key).nhuong_san_den = bay_gio + NHUONG_SAN_GIAY
    with _engine.khoa_luot(user_key):
        conv = _engine.conversation(user_key)
        conv.nhuong_san_den = bay_gio + NHUONG_SAN_GIAY
        if text:
            conv.history.append(Turn(role="assistant", content=text, at=bay_gio))
        if _engine._convstore is not None:
            try:
                _engine._convstore.save(conv)
            except Exception as e:  # noqa: BLE001
                _so_loi.ghi_loi("nguoi that noi", f"lưu mốc nhường sân hụt: {type(e).__name__}"[:200])
        vai = vai or ("buyer" if conv.role == "buyer" else "seller")
    followup_manager.cancel_followup(user_key)
    if text:
        sync_to_supabase_async(external_user_id=user_key, incoming_text="", bot_reply=text, role=vai, user_name=ten, nguoi_gui=sender)
    danh_dau = getattr(_engine._convstore, "danh_dau_nguoi_that", None)
    if danh_dau is not None:
        def chay() -> None:
            try:
                danh_dau(user_key, vai)
            except Exception as e:  # noqa: BLE001
                _so_loi.ghi_loi("nguoi that noi", f"human_touch_at hụt: {type(e).__name__}"[:200])
        threading.Thread(target=chay, daemon=True).start()


# --- Lõi gửi nhắc cho khách do trigger DB tạo (SRS-5.1zzzzzzz216) --------------------------------------------------------------------
GUI_NHAC_CHU_KY_GIAY = int(os.environ.get("GUI_NHAC_CHU_KY_GIAY", "60"))


def _gui_nhac_mot(zalo_id: str, text: str, ma: str | None = None) -> bool:
    _gui_bridge(zalo_id, text, ma=ma)   # ném lỗi khi bridge không nhận → gui_nhac đếm hụt
    return True


def _gui_boa(viec: str):
    """`_gui_nhac_mot` kèm tin phụ `$$$$$ [BOA — việc]` gửi trước (giai đoạn test, SRS-5.1zzzzzzz515). Tin phụ hụt thì bỏ qua — tin thật vẫn đi."""
    from . import che_do_test

    def gui(zalo_id: str, text: str, ma: str | None = None) -> bool:
        nhan = che_do_test.nhan_boa(viec)
        if nhan:
            try:
                _gui_bridge(zalo_id, nhan, ma=f"{ma}-nhan" if ma else None)
            except Exception:  # noqa: BLE001
                pass
        return _gui_nhac_mot(zalo_id, text, ma)
    return gui


def _ghi_loi_khach(user_key: str, text: str) -> None:
    """SRS-5.1zzzzzzz555 (audit chat Zalo P1-13): lời khách lúc người thật giữ / nhường sân vào lịch sử lõi — bot quay lại biết khách đã nói gì."""
    from .engine import Turn
    with _engine.khoa_luot(user_key):
        conv = _engine.conversation(user_key)
        conv.history.append(Turn(role="user", content=text, at=time.time()))
        if _engine._convstore is not None:
            try:
                _engine._convstore.save(conv)
            except Exception as e:  # noqa: BLE001
                _so_loi.ghi_loi("nguoi that noi", f"lưu lời khách hụt: {type(e).__name__}"[:200])


def _tep_khach(payload: ZaloBridgePayload) -> list[str]:
    ds = [*(payload.image_urls or []), payload.image_url, payload.file_url]
    return list(dict.fromkeys(u.strip() for u in ds if isinstance(u, str) and u.strip()))


def _chu_khach(payload: ZaloBridgePayload) -> str:
    """Lời khách ghi CRM / lịch sử ở các nhánh bot im. SRS-5.1zzzzzzz561: trước đây ảnh chỉ còn "[Khách gửi tin nhắn]"."""
    chu, n = (payload.text or "").strip(), len(_tep_khach(payload))
    if n and "[Khách gửi" not in chu:
        loai = ("tin nhắn thoại" if is_audio_file(payload.file_url or "", payload.file_name) else f"{n} tệp / ảnh" if payload.file_url
                else f"{n} ảnh")
        chu = f"{chu}\n[Khách gửi {loai}]".strip()
    return chu or "[Khách gửi tin nhắn]"


CAT_TEP_TOI_DA = 40   # mỗi căn: ảnh / tệp cất lúc bot im


def _cat_tep(payload: ZaloBridgePayload) -> None:
    """SRS-5.1zzzzzzz561: bot im (người thật giữ, nhường sân, vượt trần) thì tệp khách gửi vẫn được cất — chạy nền, KHÔNG gọi model. Chưa ai xem là ảnh
    nhà hay sổ hồng nên vào kho RIÊNG, dấu `an` để không tính vào số ảnh của tin. Khách mua thì chỉ có dòng chữ ở CRM."""
    uk = payload.external_user_id
    urls = [u for u in _tep_khach(payload) if not is_audio_file(u, payload.file_name if u == (payload.file_url or "").strip() else None)]
    if not urls or _engine._convstore is None or _engine._media_store is None or _engine.conversation(uk).role == "buyer":
        return

    def chay() -> None:
        try:
            tep, tong = [], 0
            for u in urls[:CAT_TEP_TOI_DA]:
                try:
                    m = _engine._fetcher(u)
                except FetchError:
                    continue
                tong += len(m.data)
                if tong > MAX_SEND_BYTES:
                    break
                tep.append(m)
            with _engine.khoa_luot(uk):
                conv = _engine.conversation(uk)
                can = conv.active
                con = max(0, CAT_TEP_TOI_DA - sum(1 for r in can.media if r.get("an")))
                refs, _ = _engine._upload_media(_engine._folder_for(can), tep[:con], rieng=True)
                co = {r.get("path") for r in can.media}
                can.media += [{**r, "an": "1"} for r in refs if r.get("path") not in co]
                _engine._convstore.save(conv)
            if len(refs) < len(urls):
                _so_loi.ghi_loi("cat tep luc bot im", f"cất được {len(refs)}/{len(urls)} tệp khách gửi")
        except Exception as e:  # noqa: BLE001
            _so_loi.ghi_loi("cat tep luc bot im", f"hụt: {type(e).__name__}")
    threading.Thread(target=chay, daemon=True, name="cat-tep").start()


def _vai_giu_ket_noi(zalo_id: str) -> str | None:
    """SRS-5.1zzzzzzz555 (audit chat Zalo P1-16): vai nhận tin giữ kết nối theo hội thoại lõi — người bán; người mua chỉ khi phía mua bật; chưa rõ → không gửi."""
    from .engine import PHIA_MUA_BAT
    from .qc_anh import _conv_co_san
    vai = getattr(_conv_co_san(_engine, zalo_id), "role", None)
    return vai if vai == "seller" or (vai == "buyer" and PHIA_MUA_BAT) else None


def _lqc_chan(zalo_id: str, loai: str) -> str | None:
    """Lý do LQC chặn tin chủ động tới người bán này (SRS-5.1zzzzzzz475), None = được gửi. Đọc hụt → không chặn (như trước khi có LQC)."""
    from . import lqc
    try:
        return lqc.ly_do_theo_ma(_engine, zalo_id, loai)
    except Exception as e:  # noqa: BLE001
        log.warning("LQC: xét %s hụt (%s)", loai, type(e).__name__)
        return None


def _ghi_lich_su_nhac(zalo_id: str, text: str, vai: str, ten: str | None, sender: str) -> None:
    """Tin nhắc đã đi: vào lịch sử lõi + CRM như tin báo căn mới; tin admin soạn (`admin_reply`) còn đặt mốc nhường sân."""
    if sender == "human":
        _nguoi_that_noi(zalo_id, text, ten, vai, "human")
        return
    from .engine import Turn
    with _engine.khoa_luot(zalo_id):
        conv = _engine.conversation(zalo_id)
        conv.history.append(Turn(role="assistant", content=text, at=time.time()))
        if _engine._convstore is not None:
            _engine._convstore.save(conv)
    sync_to_supabase_async(external_user_id=zalo_id, incoming_text="", bot_reply=text, role=vai, user_name=ten)


def _vong_gui_nhac() -> None:
    """Quét mỗi GUI_NHAC_CHU_KY_GIAY các nhắc `followup` / `sold` / `feedback` / `admin_reply` còn pending (logic ở `gui_nhac`). Tắt: GUI_NHAC=tat."""
    from . import gui_nhac
    time.sleep(75)   # lõi khởi động xong, bridge nối lại
    while True:
        try:
            kho = _engine._convstore
            if getattr(kho, "is_configured", False):
                ra = gui_nhac.chay_mot_luot(kho, _gui_boa("nhắc theo lịch"), _xung_ho_khach, _ghi_lich_su_nhac)
                if ra:
                    log.info("Gửi nhắc: %d tin (%s)", len(ra), ", ".join(str(r["kind"]) for r in ra))
        except Exception as e:  # noqa: BLE001 — một lượt hỏng không giết vòng; lỗi vào sổ
            _so_loi.ghi_loi("gui nhac", f"{type(e).__name__}: {e}"[:200])
        time.sleep(GUI_NHAC_CHU_KY_GIAY)


if os.environ.get("GUI_NHAC", "bat") != "tat" and _settings.supabase_service_role_key:
    threading.Thread(target=_vong_gui_nhac, daemon=True, name="gui-nhac").start()


NHIP_LOI_CHU_KY_GIAY = int(os.environ.get("NHIP_LOI_CHU_KY_GIAY", "60"))


def _vong_nhip_loi() -> None:
    """SRS-5.1zzzzzzz402: dấu sống `aond-core` mỗi phút. Nhịp cũ `model_chinh` chỉ có khi có lượt gọi Claude (đêm vắng khách cũng im), còn
    nhịp bridge vẫn đều khi lõi chết — nên trước đây lõi chết không ai báo. `bot_health_tick` báo khi nhịp này im quá 15 phút."""
    while True:
        _so_loi.beat("aond-core")
        time.sleep(NHIP_LOI_CHU_KY_GIAY)


if _settings.supabase_service_role_key:
    threading.Thread(target=_vong_nhip_loi, daemon=True, name="nhip-loi").start()


def _vong_bao_can_moi() -> None:
    """SRS-5.1zzzzzzz150: quét định kỳ báo khách mua có căn mới vừa nhu cầu (khung 8–21 giờ nằm trong `bao_can_moi`). Tắt: BAO_CAN_MOI=tat."""
    from . import bao_can_moi
    time.sleep(90)   # để lõi khởi động xong, bridge nối lại
    while True:
        try:
            kho = _engine._convstore
            if getattr(kho, "can_moi_khop", None) is not None:
                ra = bao_can_moi.chay_mot_luot(kho, _gui_bao_can_moi, _xung_ho_khach)
                if ra:
                    log.info("Báo căn mới: đã nhắn %d khách (%s)", len(ra), ", ".join(str(r["code"]) for r in ra))
        except Exception as e:  # noqa: BLE001 — một lượt hỏng không giết vòng; lỗi vào sổ để CRM thấy
            _so_loi.ghi_loi("bao can moi", f"{type(e).__name__}: {e}"[:200])
        time.sleep(BAO_CAN_MOI_CHU_KY_GIAY)


# SRS-5.1zzzzzzz526: phía mua tắt (PHIA_MUA) thì không báo căn mới cho người mua.
if os.environ.get("BAO_CAN_MOI", "bat") != "tat" and os.environ.get("PHIA_MUA", "tat") == "bat" and _settings.supabase_service_role_key:
    threading.Thread(target=_vong_bao_can_moi, daemon=True, name="bao-can-moi").start()

GIU_KET_NOI_CHU_KY_GIAY = int(os.environ.get("GIU_KET_NOI_CHU_KY_GIAY", "1800"))


def _vong_giu_ket_noi() -> None:
    """SRS-5.1zzzzzzz238: khách im 6–7 ngày → MỘT tin nhờ nhắn lại một chữ (logic ở `giu_ket_noi`, khung 8–21 giờ). Tắt: GIU_KET_NOI=tat."""
    from . import giu_ket_noi
    time.sleep(120)   # lõi khởi động xong, bridge nối lại
    while True:
        try:
            kho = _engine._convstore
            if getattr(kho, "is_configured", False):
                ra = giu_ket_noi.chay_mot_luot(kho, _gui_boa("giữ kết nối, câu mẫu"), _xung_ho_khach, _ghi_lich_su_nhac, lqc_chan=_lqc_chan,
                                                  vai_cua=_vai_giu_ket_noi)
                if ra:
                    log.warning("Giữ kết nối: đã nhắn %d khách", len(ra))
        except Exception as e:  # noqa: BLE001 — một lượt hỏng không giết vòng; lỗi vào sổ
            _so_loi.ghi_loi("giu ket noi", f"{type(e).__name__}: {e}"[:200])
        time.sleep(GIU_KET_NOI_CHU_KY_GIAY)


if os.environ.get("GIU_KET_NOI", "bat") != "tat" and _settings.supabase_service_role_key:
    threading.Thread(target=_vong_giu_ket_noi, daemon=True, name="giu-ket-noi").start()

HOI_CON_BAN_CHU_KY_GIAY = int(os.environ.get("HOI_CON_BAN_CHU_KY_GIAY", "1800"))


def _vong_hoi_con_ban() -> None:
    """SRS-5.1zzzzzzz295: tin rao quá 20 ngày chưa xác nhận → hỏi chủ nhà căn còn bán không (logic ở `hoi_con_ban`, khung 8–21 giờ).
    Tắt: HOI_CON_BAN=tat."""
    from . import hoi_con_ban
    time.sleep(180)   # lõi khởi động xong, bridge nối lại
    while True:
        try:
            kho = _engine._convstore
            if getattr(kho, "is_configured", False):
                ra = hoi_con_ban.chay_mot_luot(kho, _gui_boa("hỏi còn bán, câu mẫu"), _xung_ho_khach, _ghi_lich_su_nhac, lqc_chan=_lqc_chan)
                if ra:
                    log.warning("Hỏi còn bán: đã hỏi %d người bán", len(ra))
        except Exception as e:  # noqa: BLE001 — một lượt hỏng không giết vòng; lỗi vào sổ
            _so_loi.ghi_loi("hoi con ban", f"{type(e).__name__}: {e}"[:200])
        time.sleep(HOI_CON_BAN_CHU_KY_GIAY)


if os.environ.get("HOI_CON_BAN", "bat") != "tat" and _settings.supabase_service_role_key:
    threading.Thread(target=_vong_hoi_con_ban, daemon=True, name="hoi-con-ban").start()

QC_ANH_CHU_KY_GIAY = int(os.environ.get("QC_ANH_CHU_KY_GIAY", "1800"))


def _vong_qc_anh() -> None:
    """SRS-5.1zzzzzzz422 — Image LQC (Listing Quality Controller): bộ ảnh đổi thì chấm (khớp nội dung, thế mạnh đã / chưa có ảnh), ghi `_qc_anh`, nhắn chủ xin góc
    thiếu trong 8–21 giờ (logic ở `qc_anh`). Tắt: QC_ANH=tat."""
    from . import qc_anh
    time.sleep(240)
    while True:
        try:
            ra = qc_anh.chay_mot_luot(_engine, _gui_boa("chấm ảnh"), _xung_ho_khach, _ghi_lich_su_nhac)
            if ra:
                log.warning("Image LQC: đã chấm %d tin", len(ra))
        except Exception as e:  # noqa: BLE001 — một lượt hỏng không giết vòng; lỗi vào sổ
            _so_loi.ghi_loi("image lqc", f"{type(e).__name__}: {e}"[:200])
        time.sleep(QC_ANH_CHU_KY_GIAY)


if os.environ.get("QC_ANH", "bat") != "tat" and _settings.supabase_service_role_key:
    threading.Thread(target=_vong_qc_anh, daemon=True, name="image-lqc").start()

XOA_LOGO_CHU_KY_GIAY = int(os.environ.get("XOA_LOGO_CHU_KY_GIAY", "300"))


def _vong_xoa_logo() -> None:
    """SRS-5.1zzzzzzz454 — ảnh công khai mới: xoá logo / watermark / số điện thoại in đè, đóng dấu AOND, gốc giữ ở bucket riêng (logic ở
    `xoa_logo`). Chạy nền, không chặn lượt chat. Tắt: XOA_LOGO=tat."""
    from . import xoa_logo
    time.sleep(120)
    while True:
        try:
            ra = xoa_logo.chay_mot_luot(_engine)
            if ra:
                log.warning("Xoá logo: %d ảnh (%s)", len(ra), ", ".join(ra))
        except Exception as e:  # noqa: BLE001 — một lượt hỏng không giết vòng; lỗi vào sổ
            _so_loi.ghi_loi("xoa logo", f"{type(e).__name__}: {e}"[:200])
        time.sleep(XOA_LOGO_CHU_KY_GIAY)


if os.environ.get("XOA_LOGO", "bat") != "tat" and _settings.supabase_service_role_key:
    threading.Thread(target=_vong_xoa_logo, daemon=True, name="xoa-logo").start()

def _vong_che_so() -> None:
    """SRS-5.1zzzzzzz522 — anh giay to moi (bucket rieng): to den thong tin ca nhan, goc giu o thu muc goc/ (logic o `che_so`). Tat: CHE_SO=tat."""
    from . import che_so
    time.sleep(180)
    while True:
        try:
            ra = che_so.chay_mot_luot(_engine)
            if ra:
                log.warning("Che so: %d anh (%s)", len(ra), ", ".join(ra))
        except Exception as e:  # noqa: BLE001
            _so_loi.ghi_loi("che so", f"{type(e).__name__}: {e}"[:200])
        time.sleep(XOA_LOGO_CHU_KY_GIAY)


if os.environ.get("CHE_SO", "bat") != "tat" and _settings.supabase_service_role_key:
    threading.Thread(target=_vong_che_so, daemon=True, name="che-so").start()

HOI_SAU_DANG_CHU_KY_GIAY = int(os.environ.get("HOI_SAU_DANG_CHU_KY_GIAY", "600"))


def _vong_hoi_sau_dang() -> None:
    """SRS-5.1zzzzzzz432 — LQC hỏi sau đăng chạy nền: chủ không nhắn thì bot vẫn hỏi tiếp cụm sau đăng (ảnh · pháp lý · lợi thế · so sánh …),
    8–21 giờ, có trần (logic ở `hoi_sau_dang`). Tắt: HOI_SAU_DANG=tat."""
    from . import hoi_sau_dang
    time.sleep(300)
    while True:
        try:
            ra = hoi_sau_dang.chay_mot_luot(_engine, _gui_boa("hỏi sau đăng"), _ghi_lich_su_nhac)
            if ra:
                log.warning("Hỏi sau đăng (nền): đã nhắn %d chủ nhà", len(ra))
        except Exception as e:  # noqa: BLE001 — một lượt hỏng không giết vòng; lỗi vào sổ
            _so_loi.ghi_loi("hoi sau dang", f"{type(e).__name__}: {e}"[:200])
        time.sleep(HOI_SAU_DANG_CHU_KY_GIAY)


if os.environ.get("HOI_SAU_DANG", "bat") != "tat" and _settings.supabase_service_role_key:
    threading.Thread(target=_vong_hoi_sau_dang, daemon=True, name="hoi-sau-dang").start()


_CAU_DAN_THUA = re.compile(r"(?is)(?:^|(?<=\n))\s*Còn\s+(?:một|1)\s+điểm\s+em\s+cần\s+nắm\s+thêm\s*[:：]\s*")


def _thu_lai_nen(user_key: str, lam, moc: int, sau_hong: int, ten: str | None) -> None:
    """Thử lại lượt hỏng ở luồng nền. Khách đã nhắn tin mới trong lúc chờ (lịch sử dài hơn lúc hỏng) thì thôi — lượt mới đã đọc cả tin
    cũ. Trước khi chạy lại, cắt lịch sử về mốc trước lượt hỏng để tin khách không bị ghi hai lần. Vẫn hỏng → xin lỗi + báo người."""
    def chay() -> None:
        time.sleep(THU_LAI_SAU)
        try:
            with _engine.khoa_luot(user_key):   # SRS-5.1zzzzzzz84: không chạy chồng lên lượt khách vừa nhắn
                conv = _engine.conversation(user_key)
                if len(conv.history) != sau_hong:
                    return
                del conv.history[moc:]
                r = lam()
            loi = r.reply.replace("**", "").strip()
            _gui_bridge(user_key, loi)
            sync_to_supabase_async(external_user_id=user_key, incoming_text="", bot_reply=loi, role=r.role, user_name=ten)
        except Exception as e:  # noqa: BLE001
            _so_loi.ghi_loi("chat-reply thu lai", f"thử lại vẫn hỏng: {type(e).__name__}: {e}"[:200])
            try:
                _gui_bridge(user_key, _cau_theo_khach(user_key, "thu_lai_hong"))
            except Exception as e2:  # noqa: BLE001
                _so_loi.ghi_loi("chat-reply thu lai", f"gửi lời xin lỗi qua bridge hỏng: {type(e2).__name__}"[:200])
            sync_to_supabase_async(external_user_id=user_key, incoming_text="", bot_reply=_cau_theo_khach(user_key, "thu_lai_hong"), user_name=ten)
            _bao_can_nguoi_nen(user_key, "(hệ thống: lượt trả lời hỏng hai lần)", ten, "seller")

    threading.Thread(target=chay, daemon=True).start()


def _bao_can_nguoi_nen(user_key: str, trich: str, ten: str | None, role: str) -> None:
    bao = getattr(_engine._convstore, "bao_can_nguoi", None)
    if bao is None:
        return

    def chay() -> None:
        try:
            if not bao(user_key, trich, ten, role):
                _so_loi.ghi_loi("bao can nguoi", "không tìm / tạo được hội thoại để bật cờ cần người")
        except Exception as e:  # noqa: BLE001 — khách đã được trả lời; lỗi báo admin phải nằm trong sổ, không im
            _so_loi.ghi_loi("bao can nguoi", f"{type(e).__name__}: {e}"[:200])

    threading.Thread(target=chay, daemon=True).start()


def _ghi_danh_gia_nen(user_key: str, xin: bool, danh_gia: tuple[int, str] | None, ten: str | None, role: str) -> None:
    kho = _engine._convstore
    if getattr(kho, "ghi_danh_gia", None) is None:
        return

    def chay() -> None:
        try:
            if danh_gia:
                kho.ghi_danh_gia(user_key, danh_gia[0], danh_gia[1], ten, role)
            if xin:
                kho.ghi_xin_danh_gia(user_key, role, ten)
        except Exception as e:  # noqa: BLE001 — khách đã được trả lời; lỗi ghi điểm phải nằm trong sổ, không im
            _so_loi.ghi_loi("danh gia ai", f"{type(e).__name__}: {e}"[:200])

    threading.Thread(target=chay, daemon=True).start()


# Tin chữ xếp hàng chờ lượt của từng khách (SRS-5.1zzzzzzz91). Bridge đã gom tin gõ liền (0,5–1,8 s theo hình thức tin, SRS-5.1zzzzzzz482), nhưng khách nhắn tiếp LÚC BOT
# CÒN SOẠN thì mỗi tin chờ khoá lượt rồi chạy thành một lượt riêng — chat tester 20/10: 3 tin trong 18 giây → 3 bản tin trong 20 giây.
# Nay lượt nào giữ khoá thì gom MỌI tin chữ đang chờ của khách đó vào một lượt; tin đã được gom thì không chạy lượt nữa.
_cho_khoa = threading.Lock()
_cho_tin: dict[str, list[tuple[int, str]]] = {}
_cho_so = 0


NHIP_GIUA_BONG_MS = 300   # SRS-5.1zzzzzzz482
LUOT_CHAM_MS = 10_000   # SRS-5.1zzzzzzz279: lượt ≥ 10 s ghi journal kèm thời gian từng khâu


def _xep_cho(uk: str, text: str) -> int:
    global _cho_so
    with _cho_khoa:
        _cho_so += 1
        _cho_tin.setdefault(uk, []).append((_cho_so, text))
        return _cho_so


def _lay_cho(uk: str, so: int) -> list[str] | None:
    """Trong khoá lượt: mọi tin chữ đang chờ của khách, theo thứ tự đến. Tin `so` đã được lượt trước gom → None."""
    with _cho_khoa:
        ds = _cho_tin.get(uk) or []
        if all(n != so for n, _ in ds):
            return None
        _cho_tin.pop(uk, None)
        return [t for _, t in ds]


def _bo_loi_cu_neu_co_tin_moi(uk: str, moc: int, van_luot: str) -> bool:
    """SRS-5.1zzzzzzz279: còn tin chữ của khách đang chờ (tới sau khi lượt này bắt đầu) → cắt lịch sử về `moc` và đặt `van_luot` lên đầu
    hàng chờ (số 0 — lượt kế `_lay_cho` gom cả hai theo thứ tự). Không có tin chờ → False, lượt này gửi như thường."""
    with _cho_khoa:
        ds = _cho_tin.get(uk)
        if not ds:
            return False
        ds.insert(0, (0, van_luot))
    conv = _engine.conversation(uk)
    del conv.history[moc:]
    return True


# SRS-5.1zzzzzzz529 (audit 20/11 P0-2): bridge gửi lại /chat-reply một lần khi lượt quá 90 s và chờ lõi trả `in_flight` / `replayed` /
# `already_sent` (FR-162) — lõi Python chưa từng trả các cờ đó, nên lượt gửi lại chạy thành lượt THỨ HAI trên cùng tin ("khách nhắn thêm"),
# lượt đầu bị bỏ lời, khách có thể không nhận gì và tốn gấp đôi model. Sổ msg_id trong bộ nhớ: đang chạy → in_flight; xong trong 15 phút →
# phát lại câu đã lưu (replayed), kèm already_sent khi bridge đã báo mark_sent. Khởi động lại lõi thì sổ mất — chấp nhận (bridge chỉ gửi lại
# trong vòng ~2 phút).
_SO_MSG: dict[str, dict] = {}
_SO_MSG_KHOA = threading.Lock()
_SO_MSG_HAN_GIAY = 15 * 60


def _so_msg_don(bay_gio: float) -> None:
    for k in [k for k, v in _SO_MSG.items() if not v.get("dang_chay") and bay_gio - v["luc"] > _SO_MSG_HAN_GIAY]:
        _SO_MSG.pop(k, None)


@app.post("/chat-reply", response_model=ZaloBridgeResponse)
def chat_reply(payload: ZaloBridgePayload) -> ZaloBridgeResponse:
    if payload.mark_sent:
        with _SO_MSG_KHOA:
            v = _SO_MSG.get(f"{payload.external_user_id}|{payload.mark_sent}")
            if v is not None and payload.done is not False:
                v["da_gui"] = True
        return _chat_reply_that(payload)
    if not payload.msg_id:
        return _chat_reply_that(payload)
    khoa = f"{payload.external_user_id}|{payload.msg_id}"
    with _SO_MSG_KHOA:
        bay_gio = time.time()
        _so_msg_don(bay_gio)
        v = _SO_MSG.get(khoa)
        if v is not None and v.get("dang_chay"):
            log.warning("chat-reply: msg_id %s đang xử lý — trả in_flight (bridge gửi lại)", payload.msg_id)
            return _dap_rong().model_copy(update={"in_flight": True})
        if v is not None and v.get("ket_qua") is not None:
            log.warning("chat-reply: msg_id %s đã trả lời — phát lại (đã gửi=%s)", payload.msg_id, v.get("da_gui"))
            return v["ket_qua"].model_copy(update={"replayed": True, "already_sent": bool(v.get("da_gui"))})
        _SO_MSG[khoa] = {"luc": bay_gio, "dang_chay": True}
    try:
        kq = _chat_reply_that(payload)
    except BaseException:
        with _SO_MSG_KHOA:
            _SO_MSG.pop(khoa, None)
        raise
    with _SO_MSG_KHOA:
        _SO_MSG[khoa] = {"luc": time.time(), "dang_chay": False, "ket_qua": kq, "da_gui": False}
    return kq


def _chat_reply_that(payload: ZaloBridgePayload) -> ZaloBridgeResponse:
    if payload.mark_sent:
        return ZaloBridgeResponse(
            reply="ok",
            replies=[],
            nhip_go=[],
            assistant_name="",
            captured=[],
            next_field=None,
            property_score=0.0,
            user_score=0.0,
            tier="",
            completeness=0.0,
        )

    nhan_luc = datetime.now(timezone.utc).isoformat()   # giờ lõi nhận tin — CRM đo thời gian bot trả lời (SRS-5.1zzzzzzz82)
    zalo_name = payload.sender_name or payload.user_name

    # Admin đang giữ hội thoại (nút "giữ" trên /admin/tin-nhan) → bot im, chỉ ghi lời khách vào CRM cho admin đọc (SRS-5.1zzzzzzz82).
    # SRS-5.1zzzzzzz216 (chủ dự án 27/10: "làm 4 đi"): admin gõ tay trên acc clone → bridge gửi `human_note` (từ FR-141) mà lõi bỏ qua
    # trường này, coi lời admin là lời khách và trả lời chen. Nay: ghi lời admin vào lịch sử + CRM (sender "human"), bot nhường sân
    # NHUONG_SAN_GIAY, không gọi model.
    if payload.human_note:
        _nguoi_that_noi(payload.external_user_id, (payload.text or "").strip(), zalo_name)
        return _dap_rong()
    if payload.chi_ghi_crm:   # SRS-5.1zzzzzzz545: bridge đang cho khách này nghỉ (trần lượt) — tin vẫn vào CRM cho admin đọc, không gọi model
        _cat_tep(payload)
        sync_to_supabase_async(external_user_id=payload.external_user_id, incoming_text=_chu_khach(payload), bot_reply="",
                               zalo_msg_id=payload.msg_id, user_name=zalo_name, nhan_luc=nhan_luc)
        return _dap_rong()
    giu = getattr(_engine._convstore, "dang_giu_hoi_thoai", None)
    if (giu is not None and giu(payload.external_user_id)) or _dang_nhuong_san(payload.external_user_id):
        followup_manager.cancel_followup(payload.external_user_id)
        _ghi_loi_khach(payload.external_user_id, _chu_khach(payload))
        _cat_tep(payload)
        sync_to_supabase_async(external_user_id=payload.external_user_id, incoming_text=_chu_khach(payload), bot_reply="",
                               zalo_msg_id=payload.msg_id, user_name=zalo_name, nhan_luc=nhan_luc)
        return ZaloBridgeResponse(reply="", replies=[], nhip_go=[], assistant_name="", captured=[], next_field=None,
                                  property_score=0.0, user_score=0.0, tier="", completeness=0.0)

    # SRS-5.1zzzzzzz364 (chat thật 01–02/11: khách mua chỉ thả /-heart 6 lần trong 3 giờ, bot nhắn lại 4 lần "Em vẫn ở đây…", "Tim đủ đầy
    # rồi ạ ❤️…"): lượt CHỈ là cảm xúc (theo LOẠI SỰ KIỆN bridge gửi — `su_kien`, hay msg_id `react-` của bridge cũ; không đọc chữ) thì không
    # trả lời, chỉ ghi CRM. Ngoại lệ: bản nháp đang chờ duyệt (thả tim = đồng ý, FR-142), hoặc bot chưa từng nhắn khách này (chào một lần).
    if payload.su_kien == "reaction" or str(payload.msg_id or "").startswith("react-"):
        conv_cx = _engine.conversation(payload.external_user_id)
        if not cho_duyet_ban_nhap(conv_cx) and any(t.role == "assistant" for t in conv_cx.history):
            log.warning("Lượt chỉ thả cảm xúc — không trả lời")
            sync_to_supabase_async(external_user_id=payload.external_user_id, incoming_text=(payload.text or "").strip()
                                   or "[khách thả cảm xúc]", bot_reply="", zalo_msg_id=payload.msg_id, user_name=zalo_name,
                                   nhan_luc=nhan_luc)
            return _dap_rong()

    # Vượt trần người / ngày → bot im (bridge không gửi gì khi replies rỗng), không gọi model lẫn Whisper.
    # SRS-5.1zzzzzzz541 (audit ECC P1-11): vẫn ghi tin khách vào CRM (như nhánh admin giữ hội thoại) — bản trước trả rỗng TRƯỚC khi đồng
    # bộ, admin không đọc được khách nói gì; `han_muc` ghi sổ lỗi để còi báo admin.
    # SRS-5.1zzzzzzz544 (audit ECC chat Zalo P1-2): đếm SAU các nhánh không gọi model (tin admin gõ tay, hội thoại admin đang giữ / nhường sân,
    # lượt chỉ thả cảm xúc) — bản trước đếm cả những lượt đó vào trần của khách.
    if not _han_muc.cho_phep(payload.external_user_id):
        _cat_tep(payload)
        sync_to_supabase_async(external_user_id=payload.external_user_id, incoming_text=_chu_khach(payload), bot_reply="",
                               zalo_msg_id=payload.msg_id, user_name=zalo_name, nhan_luc=nhan_luc)
        return ZaloBridgeResponse(reply="", replies=[], nhip_go=[], assistant_name="", captured=[], next_field=None,
                                  property_score=0.0, user_score=0.0, tier="", completeness=0.0)

    # 1. Check if incoming file/message is a voice note
    audio_url = None
    if payload.file_url and is_audio_file(payload.file_url, payload.file_name):
        audio_url = payload.file_url
    elif "[Khách gửi tin nhắn thoại" in payload.text and payload.file_url:
        audio_url = payload.file_url

    # 2. Separate image URLs from audio URLs
    media_urls = []
    if payload.image_urls:
        for u in payload.image_urls:
            if u and isinstance(u, str) and u.strip() and u.strip() not in media_urls:
                if not is_audio_file(u):
                    media_urls.append(u.strip())
                elif not audio_url:
                    audio_url = u.strip()

    if payload.image_url and payload.image_url.strip() and payload.image_url.strip() not in media_urls:
        if not is_audio_file(payload.image_url):
            media_urls.append(payload.image_url.strip())
        elif not audio_url:
            audio_url = payload.image_url.strip()

    if payload.file_url and payload.file_url.strip() and payload.file_url.strip() not in media_urls and not audio_url:
        # Non-audio file (e.g. PDF / DOCX)
        media_urls.append(payload.file_url.strip())

    incoming_text = payload.text.strip() if payload.text else ""

    # 3. Handle Voice Note transcription via Groq Whisper API
    if audio_url or "[Khách gửi tin nhắn thoại" in incoming_text:
        if audio_url:
            log.info("Voice note detected from %s: %s", payload.external_user_id, audio_url)
            transcribed = transcribe_voice_url(
                audio_url,
                groq_api_key=_settings.groq_api_key,
                model=_settings.groq_whisper_model,
            )
            if transcribed:
                log.info("Voice note transcribed for %s: '%s'", payload.external_user_id, transcribed)
                incoming_text = f"[Tin nhắn thoại của khách]: \"{transcribed}\""
            else:
                log.warning("Voice note transcription failed for %s", payload.external_user_id)
                incoming_text = "[Khách gửi tin nhắn thoại nhưng âm thanh bị rè hoặc không nghe rõ tiếng]"
                _so_loi.ghi_loi("stt tin thoai", "không chép được tin thoại ra chữ"
                                + ("" if _settings.groq_api_key else " (chưa có GROQ_API_KEY)"))
        else:
            incoming_text = "[Khách gửi tin nhắn thoại nhưng không tìm thấy file ghi âm]"
            _so_loi.ghi_loi("stt tin thoai", "bridge báo tin thoại nhưng không kèm link ghi âm")

    # 3b. Sticker: một lượt đọc ảnh rẻ (Gemini trước) cho biết khách CHÀO / cảm ơn / … — thay chuỗi trung tính của bridge (SRS-5.1zzzzzzz122).
    if payload.sticker_url and STICKER_TRUNG_TINH in incoming_text:
        incoming_text = incoming_text.replace(
            STICKER_TRUNG_TINH, doc_sticker(_engine._provider, payload.sticker_url, payload.sticker_text or ""), 1)

    # 3c. Lệnh gõ tay trên Zalo (SRS-5.1zzzzzzz211): /quit xoá sạch phiên của người gõ; /state, /listings, /whoami… trả tin debug "$$$$$ " — không qua
    # model, không vào lịch sử, không ghi CRM. /link chỉ bỏ chữ lệnh rồi đi tiếp đường thường.
    if not media_urls and lenh_zalo.ten_lenh(incoming_text) and _duoc_dung_lenh(payload.external_user_id, lenh_zalo.ten_lenh(incoming_text)):
        with _engine.khoa_luot(payload.external_user_id):
            _dat_so_nhan(payload.external_user_id, payload.so_nhan)
            kq_lenh = lenh_zalo.chay(_engine, payload.external_user_id, incoming_text, huy_nhac=followup_manager.cancel_followup)
        if kq_lenh.text_moi is None:
            log.warning("Lệnh Zalo: %s (%d bong bóng)", lenh_zalo.ten_lenh(incoming_text), len(kq_lenh.replies))
            return ZaloBridgeResponse(reply="\n\n".join(kq_lenh.replies), replies=kq_lenh.replies, nhip_go=[], assistant_name="", captured=[],
                                      next_field=None, property_score=0.0, user_score=0.0, tier="", completeness=0.0)
        incoming_text = kq_lenh.text_moi

    # 4. Dispatch to Engine
    uk = payload.external_user_id
    if media_urls:
        caption = incoming_text or None
        lam = lambda: _engine.handle_media_batch(uk, media_urls, caption=caption)  # noqa: E731
        if not incoming_text:
            incoming_text = f"[Khách gửi {len(media_urls)} tệp tin/ảnh: {', '.join(media_urls)}]"
    else:
        incoming_text = incoming_text or "[Khách gửi tin nhắn]"
        lam = lambda: _engine.handle(uk, incoming_text)  # noqa: E731
        so_cho = _xep_cho(uk, incoming_text)
    # SRS-5.1zzzzzzz82: lượt hỏng (API quá tải / mạng / model trả rỗng) trước đây ra 500 → bridge không gửi gì, khách bị bỏ lơ
    # (sổ lỗi "bridge xử lý tin gom"), hoặc nhận "kết nối mạng gián đoạn, nhắn lại giúp em". Nay: câu giữ chỗ + tự thử lại nền.
    # SRS-5.1zzzzzzz84: một khách — một lượt một lúc (Engine.khoa_luot); tin nhắn tới lúc bot còn soạn thì chờ lượt trước xong.
    t_khoa = time.perf_counter()
    with _engine.khoa_luot(uk):
        cho_luot = int((time.perf_counter() - t_khoa) * 1000)
        _dat_goi_y_xung_ho(uk, payload.gioi_tinh)
        _dat_so_nhan(uk, payload.so_nhan)
        # SRS-5.1zzzzzzz270: tin khách bấm "Trả lời" — chỉ cho lượt này (gán mỗi request, không có thì xoá, không sót sang lượt sau).
        _engine.conversation(uk).tin_tra_loi = (payload.quote_text or "").strip()[:1500]
        if not media_urls:
            gom = _lay_cho(uk, so_cho)
            if gom is None:   # tin này đã nằm trong lượt trước — chỉ ghi lời khách vào CRM, không trả lời riêng
                sync_to_supabase_async(external_user_id=uk, incoming_text=incoming_text, bot_reply="",
                                       zalo_msg_id=payload.msg_id, role=_engine.conversation(uk).role, user_name=zalo_name,
                                       nhan_luc=nhan_luc)
                return ZaloBridgeResponse(reply="", replies=[], nhip_go=[], assistant_name="", captured=[], next_field=None,
                                          property_score=0.0, user_score=0.0, tier="", completeness=0.0)
            if len(gom) > 1:
                log.info("gom %d tin chờ thành một lượt", len(gom))
                van_gom = "\n".join(gom)
                lam = lambda: _engine.handle(uk, van_gom)  # noqa: E731
        moc = len(_engine.conversation(uk).history)
        co_truoc = _engine.chup_co_da_noi(uk)
        ket_noi.dem_lai()
        t0 = time.perf_counter()
        try:
            r = lam()
            loi_luot = None
        except Exception as e:  # noqa: BLE001
            loi_luot, sau_hong = e, len(_engine.conversation(uk).history)
        tong = int((time.perf_counter() - t0) * 1000)
        mang = ket_noi.da_dem()
        thoi_gian = dict(getattr(_engine.conversation(uk), "do_luot", {}) or {})
        # SRS-5.1zzzzzzz279 (chủ dự án test mua 29/10: "cần mua nhà khu vực bình tân" rồi 6 giây sau "giá tầm 3 4 tỉ" — bot trả lời tin
        # đầu bằng "Ngân sách anh dự kiến … tầm bao nhiêu ạ?" rồi mới gợi căn): khách nhắn thêm TRONG LÚC bot soạn thì lời vừa soạn đã cũ —
        # như người thật đọc tin mới rồi mới gửi: bỏ lời này (cắt lịch sử về mốc), trả tin vừa xử lý về đầu hàng chờ để lượt kế đọc gộp.
        if loi_luot is None and not media_urls and _bo_loi_cu_neu_co_tin_moi(uk, moc, "\n".join(gom)):
            log.warning("bỏ lời lượt cũ: khách nhắn thêm trong lúc soạn (%d ms)", tong)
            _engine.tra_co_da_noi(uk, co_truoc)   # SRS-5.1zzzzzzz555 (audit chat Zalo P1-15): khách chưa thấy lời này — cờ "đã nói" trả lại
            sync_to_supabase_async(external_user_id=uk, incoming_text=incoming_text, bot_reply="",
                                   zalo_msg_id=payload.msg_id, role=_engine.conversation(uk).role, user_name=zalo_name,
                                   nhan_luc=nhan_luc)
            return ZaloBridgeResponse(reply="", replies=[], nhip_go=[], assistant_name="", captured=[], next_field=None,
                                      property_score=0.0, user_score=0.0, tier="", completeness=0.0)
        # SRS-5.1zzzzzzz555 (audit chat Zalo P1-14): người thật gõ tay trong lúc bot soạn → bỏ lời bot (khách chưa thấy), giữ lời khách.
        if _dang_nhuong_san(uk):   # cả khi lượt lỗi: không gửi câu giữ chỗ chen lời người thật, không thử lại nền
            hs = _engine.conversation(uk).history
            while len(hs) > moc and hs[-1].role == "assistant":
                hs.pop()
            _engine.tra_co_da_noi(uk, co_truoc, giu=("_sau_da_hoi",))   # lượt khách giữ, không đọc lại: điều khách vừa nói (sổ / ảnh) giữ
            log.warning("bỏ lời lượt: người thật vào cuộc trong lúc soạn")
            sync_to_supabase_async(external_user_id=uk, incoming_text=incoming_text, bot_reply="", zalo_msg_id=payload.msg_id,
                                   role=_engine.conversation(uk).role, user_name=zalo_name, nhan_luc=nhan_luc)
            return _dap_rong()
    thoi_gian["con_lai"] = max(0, tong - sum(thoi_gian.values()))
    thoi_gian["tong"] = tong
    thoi_gian.update(mang)   # gọi Supabase mấy lần, tổng bao nhiêu ms — đã nằm trong các khâu trên (SRS-563)
    thoi_gian["cho_luot"] = cho_luot          # chờ lượt trước của cùng khách xong (khoa_luot)
    # SRS-5.1zzzzzzz279: lõi không cấu hình logging nên `info` không ra journal (SRS-233) — lượt chậm (≥ LUOT_CHAM_MS) ghi `warning` để biết chậm ở khâu nào.
    (log.warning if tong >= LUOT_CHAM_MS else log.info)("thời gian lượt (ms): %s", thoi_gian)   # chỉ con số — không dữ liệu khách
    if loi_luot is not None:
        e = loi_luot
        _so_loi.ghi_loi("chat-reply", f"lượt trả lời hỏng, giữ chỗ rồi thử lại: {type(e).__name__}: {e}"[:200])
        giu_cho = _cau_theo_khach(uk, "giu_cho")
        sync_to_supabase_async(external_user_id=uk, incoming_text=incoming_text, bot_reply=giu_cho,
                               zalo_msg_id=payload.msg_id, user_name=zalo_name, nhan_luc=nhan_luc)
        _thu_lai_nen(uk, lam, moc, sau_hong, zalo_name)
        return ZaloBridgeResponse(reply=giu_cho, replies=[giu_cho], nhip_go=[0], assistant_name="", captured=[],
                                  next_field=None, property_score=0.0, user_score=0.0, tier="", completeness=0.0)

    # Clean asterisks so Zalo displays clean text without markdown markup
    cleaned_reply = r.reply.replace("**", "").strip()
    # SRS-5.1zzzzzzz136 (Lê Quang 22/10: "Còn một điểm em cần nắm thêm: cái này bỏ đi"): câu dẫn thừa của model, bỏ cứng ở lối ra.
    cleaned_reply = _CAU_DAN_THUA.sub("", cleaned_reply).lstrip()

    # Deliver via paced bubbles: listing drafts and any formatted ad (bullets / '---') stay as ONE whole message — chunk_reply
    # nhận tin rao theo bố cục, không so chữ "Em sẽ rao như vầy" (SRS-5.1zzzzzzz64). SRS-5.1zzzzzzz373 (chủ dự án 03/11 "câu này tách ra"):
    # câu chat trước 📋 và câu chốt sau bản tin là tin RIÊNG; chỉ thân bản tin giữ nguyên khối.
    if r.is_listing_post:
        bubbles = tach_tin_ban_tin(cleaned_reply) or [cleaned_reply]
    else:
        bubbles = [c.replace("**", "") for c in chunk_reply(cleaned_reply)]
    # SRS-5.1zzzzzzz482 (chủ dự án 13/11: "rep càng nhanh càng tốt"): bỏ nghỉ "đang gõ" theo độ dài (0,3–2 s mỗi bong bóng) — giữa các bong
    # bóng chỉ chừa NHIP_GIUA_BONG_MS cho Zalo giao đúng thứ tự (quyết định 25/08 ở bridge).
    nhip_go = [NHIP_GIUA_BONG_MS for _ in bubbles]
    # SRS-5.1zzzzzzz252: tin phụ "$$$$$ Đã trích xuất" (công tắc AIOI_DONG_TRICH_XUAT) gửi TRƯỚC lời bot (SRS-136: người cầm máy thấy ngay đâu là
    # debug) — nằm trong `replies`, không vào `reply` hay lịch sử hội thoại; CRM lưu ở cột riêng `messages.ghi_chu_test` (SRS-5.1zzzzzzz472).
    if getattr(r, "chu_thich", ""):
        bubbles.insert(0, r.chu_thich)
        nhip_go.insert(0, 0)
    captured = r.captured
    if r.role == "buyer" and r.lead:
        lead_fields = [k for k, v in r.lead.fields.items() if v]
        captured = list(dict.fromkeys(captured + lead_fields))

    # Real-time async sync to Supabase CRM (shows on https://aioinhadat.vercel.app/admin/tin-nhan)
    sync_to_supabase_async(
        external_user_id=payload.external_user_id,
        incoming_text=incoming_text,
        bot_reply=cleaned_reply,
        zalo_msg_id=payload.msg_id,
        role=r.role,
        user_name=zalo_name,
        nhan_luc=nhan_luc,
        ghi_chu=getattr(r, "chu_thich", "") or "",
    )

    # Khách xin gặp người thật (lượt AI đọc, đã kiểm trích dẫn) → bật cờ + nhắn admin, chạy nền (SRS-5.1zzzzzzz82).
    if r.can_nguoi_that:
        _bao_can_nguoi_nen(payload.external_user_id, r.can_nguoi_that, zalo_name, r.role)
    # Chấm sao cho AI (SRS-5.1zzzzzzz104): ghi lúc xin / điểm khách chấm (≤ 2 sao báo admin), chạy nền.
    if r.xin_danh_gia or r.danh_gia:
        _ghi_danh_gia_nen(payload.external_user_id, r.xin_danh_gia, r.danh_gia, zalo_name, r.role)

    # Cancel previous follow-up timer for this user and schedule a new 5-minute inactivity follow-up
    followup_manager.cancel_followup(payload.external_user_id)
    # SRS-5.1zzzzzzz421: tin đã lên web mà còn ảnh để xin → nhắc sau SAU_DANG_NHAC_GIAY (10 phút), xin ảnh trước.
    xin_anh = r.role == "seller" and con_xin_anh_sau_dang(_engine.conversation(payload.external_user_id), _engine._max_photos)
    if r.role == "seller" and (r.completeness < 1.0 or xin_anh):
        followup_manager.schedule_followup(
            user_key=payload.external_user_id,
            engine=_engine,
            user_name=zalo_name,
            role=r.role,
            delay_seconds=SAU_DANG_NHAC_GIAY if xin_anh else None,
        )

    photos = anh_gui_kem(payload.external_user_id, r.role, payload.text)
    # SRS-5.1zzzzzzz145: căn bot vừa giới thiệu (có link trong lời) → 1–2 ảnh mỗi căn nếu căn đã có ảnh công khai
    photos = (photos + anh_can_gui_kem(payload.external_user_id, r.role, cleaned_reply, xin=r.xin_anh))[:6]
    photos = (list(r.ban_ve) + [p for p in photos if p not in r.ban_ve])[:6]   # bản vẽ khách xin đi trước (SRS-5.1zzzzzzz249)

    return ZaloBridgeResponse(
        reply=cleaned_reply,
        replies=bubbles,
        nhip_go=nhip_go,
        assistant_name=r.assistant_name,
        captured=captured,
        next_field=r.next_field,
        property_score=r.property_score,
        user_score=r.user_score,
        tier=r.tier,
        completeness=r.completeness,
        photos=photos,
        tha_tim=bool(r.tha_tim),
    )


@app.post("/trigger-followup/{user_key}")
def trigger_followup(user_key: str):
    followup_manager.cancel_followup(user_key)
    followup_manager._execute_followup(user_key, _engine)
    return {"ok": True, "message": f"Follow-up triggered for {user_key}"}


@app.post("/reset/{user_key}")
def reset_user(user_key: str):
    followup_manager.cancel_followup(user_key)
    _engine.reset(user_key)
    return {"ok": True, "message": f"Reset conversation and listing for {user_key}"}


