"""Báo khách mua khi có căn mới vừa nhu cầu (SRS-5.1zzzzzzz150, chủ dự án 23/10/2026: "lúc người ta tìm mua có cơ chế nhắc khi có căn mới
vừa tiêu chí ko, nhắn thẳng vào zalo" → "có… khung giờ 8–21 giờ… căn vượt ngân sách một chút báo luôn").

Lõi quét định kỳ (`server._vong_bao_can_moi`), KHÔNG qua trigger DB cũ `bao_tin_moi_khop` (đọc ô `area` / `budget` mà lõi Python không ghi — luôn
trượt — và tin nó đẻ ra không ai gửi vì edge function `nudge` đã gỡ). Mỗi lượt:
  1. chỉ chạy trong khung 8–21 giờ (giờ Việt Nam); ngoài khung thì để lượt sau, KHÔNG xếp hàng gửi sáng hôm sau (căn có thể đã bán);
  2. tin vừa lên kệ: `status = dang_ban`, tạo trong 7 ngày, cập nhật trong 36 giờ;
  3. khách: có hội thoại mua nhắn trong 30 ngày, không đang chờ người (`needs_human` / `human_hold`), có khu vực hoặc ngân sách, chưa bảo
     "đừng báo nữa" (`buyers.bao_can_moi`, SRS-5.1zzzzzzz175);
  4. MỖI khách tối đa một tin / 24 giờ và MỘT căn / tin; một căn không báo hai lần cho một khách (sổ: `reminders` kind `match`); căn khách
     đã chê trong chat (`interests.trang_thai = khong_hop`) không báo;
  5. khớp cứng: bán / thuê, loại, khu vực, giá ≤ ngân sách × 1,15 — căn vượt ngân sách vẫn báo, nói rõ vượt khoảng bao nhiêu %.
Câu chữ do code ghép từ cột thật (không gọi AI, không tốn quota): câu mẫu `bao_can_moi` / `bao_can_moi_vuot` (chủ dự án sửa ở CRM).
SRS-5.1zzzzzzz151: căn có ảnh công khai (`listing_photos_v`) thì gửi kèm ảnh sau tin chữ; căn chưa có ảnh thì chỉ gửi chữ.

SRS-5.1zzzzzzz159 (chủ dự án 23/10: "3 4 tin gì đó, nghe người hơn tí"): tin báo tách 4 tin Zalo ngắn — mở lời · thông số + vì sao hợp · link (ảnh tối đa 4 đi
ngay sau) · câu hỏi lịch xem; mỗi đoạn cách nhau một dòng trống trong câu mẫu là một tin."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Callable

from .xung_ho import goi_toi
from . import cau_mau
from .anh_can import _LINK_CAN
from .mua import SITE_URL, _LOAI_MUA_SANG_DB, _TEN_LOAI, _can_xe_hoi, _q, bo_can_trung_nha, co_tieu_chi, khu_cua, mau_khu_tron

log = logging.getLogger(__name__)

GIO_BAT_DAU = 8        # giờ Việt Nam (UTC+7, không đổi giờ mùa hè)
GIO_KET_THUC = 21       # chủ dự án 12/11 (SRS-5.1zzzzzzz423): "tới 9h tối lun cũng dc" — trước là 20
TIN_MOI_TAO_NGAY = 7
TIN_MOI_CAP_NHAT_GIO = 36
KHACH_NHAN_TRONG_NGAY = 30
VAN_GIO = 24
TRAN_VUOT = 1.15
TOI_DA_TIN_MOI_LUOT = 20   # tin ĐÃ GỬI mỗi lượt, không phải khách đã xét — SRS-5.1zzzzzzz560: cắt 20 khách đầu thì khách sau không bao giờ được xét
SO_KIEU = 4            # số kiểu văn phong tin báo (câu mẫu `bao_can_moi`, `_2`, `_3`, `_4` và bản `_vuot`) — SRS-5.1zzzzzzz188
DANG_CHAT_PHUT = 30    # SRS-5.1zzzzzzz278: khách nhắn trong 30 phút qua = đang chat — không chen tin báo vào giữa (lượt chat tự gợi căn)
TOI_DA_ANH = 4         # ảnh đính kèm mỗi tin báo (SRS-5.1zzzzzzz159, chủ dự án 23/10: "3 4 tấm ảnh"; bridge /send cũng chặn ở 4)

_O_NHU_CAU = ("loai_giao_dich", "loai_bds", "ngan_sach", "khu_vuc", "so_phong_ngu", "yeu_cau_xe_hoi")


def trong_khung_gio(bay_gio: datetime) -> bool:
    gio = (bay_gio.astimezone(timezone.utc) + timedelta(hours=7)).hour
    return GIO_BAT_DAU <= gio < GIO_KET_THUC


def nhu_cau_tu_ho_so(pref: dict[str, Any] | None) -> SimpleNamespace:
    """`buyers.preferences` (khoá lõi ghi) → đối tượng giống `BuyerLead` cho `co_tieu_chi` / `can_moi_khop`."""
    p = {k: v for k, v in (pref or {}).items() if v}
    thue = str(p.get("loai_giao_dich") or "").strip().lower() in ("thue", "thuê", "cho_thue")
    return SimpleNamespace(loai_giao_dich="thue" if thue else "mua", fields=p,
                           **{k: p.get(k) for k in _O_NHU_CAU if k != "loai_giao_dich"})


def cac_bo_nhu_cau(kho: Any, lst: str) -> dict[str, list[dict]]:
    """buyer_id → `preferences` từng bộ nhu cầu CÒN tìm (`buyer_needs`, bộ đang nói trước); khách thôi tìm mọi bộ → [] (SRS-5.1zzzzzzz560: bản trước
    không có khoá nên rơi về `buyers.preferences` cũ, vẫn báo). Không có dòng nào / lỗi đọc → không có khoá."""
    try:
        rows = kho._get(f"buyer_needs?buyer_id=in.({lst})&select=buyer_id,preferences,dang_tim"
                        f"&order=dang_noi.desc,updated_at.desc")
    except Exception as e:  # noqa: BLE001
        log.warning("bao_can_moi: đọc buyer_needs lỗi: %s", e)
        return {}
    ra: dict[str, list[dict]] = {}
    for r in rows or []:
        if r.get("buyer_id"):
            ra.setdefault(r["buyer_id"], []).extend([r["preferences"]] if r.get("dang_tim") and r.get("preferences") else [])
    return ra


def mo_ta_can(c: dict) -> str:
    """Một cụm tả căn: loại, đường (không số nhà), phường, quận, diện tích, giá, phòng ngủ. Viết đủ chữ, không "P." "Q."."""
    vi_tri = ", ".join(str(c[k]) for k in ("street", "ward", "district") if c.get(k))
    phan = [_TEN_LOAI.get(str(c.get("property_type")), "bất động sản") + (f" {vi_tri}" if vi_tri else "")]
    if isinstance(c.get("area_m2"), (int, float)):
        phan.append(f"{c['area_m2']:g}m²")
    if c.get("price_raw"):
        phan.append(f"giá {c['price_raw']}")
    if c.get("bedrooms"):
        phan.append(f"{c['bedrooms']} phòng ngủ")
    return ", ".join(phan)


# Chữ mở câu "vì sao hợp" theo kiểu văn phong (SRS-5.1zzzzzzz188); kiểu 0 giữ "Hợp vì" như trước.
MO_VI_SAO = ("Hợp vì", "Khớp ở chỗ", "Điểm cộng là", "Được cái")


def vi_sao_hop(c: dict, lead: Any = None, kieu: int = 0) -> str:
    """Một câu "Hợp vì …" ghép từ ĐÚNG những điều bộ lọc cứng của `can_moi_khop` đã kiểm (khu vực, loại, giá, xe hơi) — không bịa, không gọi AI.
    Giá chỉ nêu khi căn trong ngân sách (căn vượt ngân sách thì câu mẫu `bao_can_moi_vuot` tự nói phần vượt). Không có gì để nói → ""."""
    if lead is None:
        return ""
    f = getattr(lead, "fields", {}) or {}
    g = lambda k: str(getattr(lead, k, None) or f.get(k) or "").strip()   # noqa: E731
    phan: list[str] = []
    khu = khu_cua(lead)
    if khu:   # khách tìm nhiều khu: chỉ nêu khu căn này trúng (SRS-5.1zzzzzzz560)
        noi = " | ".join(str(c.get(k) or "") for k in ("district", "ward", "street"))
        phan.append("đúng khu " + ", ".join([k for k in khu if re.search(mau_khu_tron([k]), noi, re.I)] or khu))
    ten_loai = _TEN_LOAI.get(_LOAI_MUA_SANG_DB.get(g("loai_bds").lower(), ""))
    if ten_loai:
        phan.append(f"đúng loại {ten_loai}")
    if g("ngan_sach") and not c.get("_vuot_ngan_sach"):
        phan.append(f"giá trong ngân sách {g('ngan_sach')}")
    if _can_xe_hoi(lead):
        phan.append("xe hơi vào được")
    cau = (f"{MO_VI_SAO[kieu % len(MO_VI_SAO)]} " + ", ".join(phan) + ".") if phan else ""
    if c.get("_thieu_pn"):   # SRS-5.1zzzzzzz177: nói thẳng điểm lệch phòng ngủ, không giấu
        co, can_ = c["_thieu_pn"]
        cau += (" Lưu ý căn chưa rõ số phòng ngủ." if co is None else f" Lưu ý căn có {co} phòng ngủ, ít hơn {can_} phòng khách cần.")
    return cau.strip()


def viet_tin(c: dict, xung_ho: str = "unknown", lead: Any = None, kieu: int = 0, ten: str | None = None, nhan: str | None = None) -> str:
    """Tin báo một căn — nhiều đoạn cách nhau một dòng trống, MỖI ĐOẠN là một tin Zalo (mở lời · thông số + vì sao hợp · link · câu hỏi lịch xem).
    `xung_ho`: khách tự xưng gì (engine); `ten` = tên trợ lý — khách xưng em / cháu thì bot xưng anh / chị / cô / chú theo tên (SRS-5.1zzzzzzz214).
    `kieu` (SRS-5.1zzzzzzz188, chủ dự án 26/10: hai tin báo liền nhau trùng văn phong): 0..SO_KIEU-1, chọn câu mẫu `bao_can_moi` / `_2` / `_3` / `_4`
    (bản `_vuot` khi vượt ngân sách) và chữ mở "vì sao hợp"; `chay_mot_luot` xoay theo số tin báo đã gửi cho khách nên hai tin liền nhau luôn khác kiểu."""
    goi, toi = goi_toi(xung_ho, ten)
    mo_ta = mo_ta_can(c)
    vi_sao = vi_sao_hop(c, lead, kieu)
    if nhan:   # SRS-5.1zzzzzzz289: khách có ≥ 2 bộ nhu cầu — nói căn này cho bộ nào ("mua ở" hay "cho con")
        vi_sao = (vi_sao[:-1] if vi_sao.endswith(".") else vi_sao) + f" (nhu cầu «{nhan}»)." if vi_sao else f"Căn này cho nhu cầu «{nhan}»."
    if c.get("can_kiem_chung"):   # SRS-5.1zzzzzzz553 (audit 25/11 P2): người rao hạng Đồng, căn thứ 6 trở đi — nói rõ như lời chat (`dong_can`)
        vi_sao = (vi_sao + " " if vi_sao else "") + "Lưu ý thông tin căn này còn cần kiểm chứng thêm."
    bien = {"toi": toi, "mo_ta": mo_ta, "Mo_ta": mo_ta[:1].upper() + mo_ta[1:], "vi_sao": vi_sao,
            "link": f"{SITE_URL}/nha-dat/{c.get('code')}"}
    kieu = kieu % SO_KIEU
    hau = "" if kieu == 0 else f"_{kieu + 1}"
    mau = (cau_mau.cau(f"bao_can_moi_vuot{hau}", goi, pct=c["_vuot_ngan_sach"], **bien) if c.get("_vuot_ngan_sach")
           else cau_mau.cau(f"bao_can_moi{hau}", goi, **bien))
    return "\n\n".join(d.strip() for d in re.split(r"\n\s*\n", mau) if d.strip())


def tach_tin(tin: str) -> list[str]:
    """Tin báo → các tin Zalo gửi lần lượt (mỗi đoạn một tin). Chỉ tách theo dòng trống, không đọc ý."""
    return [d.strip() for d in re.split(r"\n\s*\n", tin or "") if d.strip()]


def anh_cua_can(kho: Any, code: str | None) -> list[str]:
    """Ảnh công khai của căn (ảnh bìa trước), tối đa `TOI_DA_ANH`, chỉ https. Không có ảnh / lỗi mạng → [] (tin báo vẫn đi, chỉ có chữ)."""
    if not code:
        return []
    try:
        dong = kho._get(f"listing_photos_v?code=eq.{_q(str(code))}&select=url&order=is_cover.desc.nullslast,sort_order.asc&limit=6")
    except Exception as e:  # noqa: BLE001 — ảnh là phần thêm
        log.warning("bao_can_moi: đọc ảnh căn lỗi (%s)", type(e).__name__)
        return []
    ra: list[str] = []
    for d in dong:
        u = d.get("url")
        if isinstance(u, str) and u.startswith("https://") and u not in ra:
            ra.append(u)
    return ra[:TOI_DA_ANH]


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat()


def chay_mot_luot(kho: Any, gui: Callable[[str, str, str | None, dict, list[str]], bool], xung_ho_cua: Callable[[str], str] | None = None,
                  bay_gio: datetime | None = None) -> list[dict]:
    """Một lượt quét. `gui(zalo_id, tin, ten, can, anh)` gửi thật (chữ rồi tới ảnh `anh`) và trả True nếu bridge nhận; hụt thì lượt sau thử lại. Trả danh sách đã báo."""
    from .engine import SO_TU_VAN, _la_id_thu
    bay_gio = bay_gio or datetime.now(timezone.utc)
    if not (getattr(kho, "is_configured", False) and trong_khung_gio(bay_gio)):
        return []
    moi = kho._get("listings?status=eq.dang_ban"
                   f"&created_at=gte.{_q(_iso(bay_gio - timedelta(days=TIN_MOI_TAO_NGAY)))}"
                   f"&updated_at=gte.{_q(_iso(bay_gio - timedelta(hours=TIN_MOI_CAP_NHAT_GIO)))}"
                   "&select=id,sellers!listings_seller_id_fkey(zalo_user_id)&limit=50")
    ids = [r["id"] for r in moi if r.get("id")]
    chu = {r["id"]: (r.get("sellers") or {}).get("zalo_user_id") for r in moi if r.get("id")}   # không báo khách căn chính khách rao (SRS-560)
    if not ids:
        return []
    hoi = kho._get(f"conversations?buyer_id=not.is.null&needs_human=eq.false&human_hold=eq.false"
                   f"&last_message_at=gte.{_q(_iso(bay_gio - timedelta(days=KHACH_NHAN_TRONG_NGAY)))}"
                   f"&last_message_at=lt.{_q(_iso(bay_gio - timedelta(minutes=DANG_CHAT_PHUT)))}"
                   f"&select=id,buyer_id&order=last_message_at.desc&limit=200")
    bids = list(dict.fromkeys(r["buyer_id"] for r in hoi if r.get("buyer_id")))
    if not bids:
        return []
    da_gioi_thieu = can_da_gioi_thieu(kho, hoi, bay_gio)   # SRS-5.1zzzzzzz177: căn bot đã dán link trong chat thì không báo lại
    lst = ",".join(_q(b) for b in bids)
    khach = kho._get(f"buyers?id=in.({lst})&zalo_user_id=not.is.null&select=id,name,zalo_user_id,preferences,bao_can_moi")
    da_bao = kho._get(f"reminders?kind=eq.match&buyer_id=in.({lst})"
                      f"&created_at=gte.{_q(_iso(bay_gio - timedelta(days=KHACH_NHAN_TRONG_NGAY)))}&select=buyer_id,listing_id,created_at")
    # SRS-5.1zzzzzzz175: căn khách đã chê trong chat không báo lại.
    che = kho._get(f"interests?buyer_id=in.({lst})&trang_thai=eq.khong_hop&select=buyer_id,listing_id")
    bo_theo_khach = cac_bo_nhu_cau(kho, lst)
    moc_van = bay_gio - timedelta(hours=VAN_GIO)
    ra: list[dict] = []
    hut = 0
    for k in khach:
        if max(len(ra), hut) >= TOI_DA_TIN_MOI_LUOT:
            break
        bid, zalo = k["id"], k["zalo_user_id"]
        if k.get("bao_can_moi") is False or _la_id_thu(zalo):
            continue   # SRS-5.1zzzzzzz175: khách đã bảo đừng báo căn nữa; ID thử không có người nhận (SRS-5.1zzzzzzz560)
        mine = [r for r in da_bao if r.get("buyer_id") == bid]
        if any(_den_luc(r.get("created_at")) > moc_van for r in mine):
            continue   # van 24 giờ: một khách một tin báo căn mỗi ngày
        da = ({r.get("listing_id") for r in mine} | {r.get("listing_id") for r in che if r.get("buyer_id") == bid}
              | da_gioi_thieu.get(bid, set()) | {i for i, z in chu.items() if z == zalo})
        # SRS-5.1zzzzzzz286: một khách nhiều bộ nhu cầu (mua ở, đầu tư, tìm giùm con) — xét từng bộ, bộ đang nói trước; bộ đầu tiên có căn
        # khớp thì báo (vẫn ≤ 1 tin / khách / 24 giờ). Khách chưa có dòng `buyer_needs` → `preferences` như trước.
        can, lead = [], None
        cac_bo = bo_theo_khach.get(bid, [k.get("preferences")])
        for pref in cac_bo:
            lead = nhu_cau_tu_ho_so(pref)
            if not co_tieu_chi(lead):
                continue
            can = kho.can_moi_khop(lead, [i for i in ids if i not in da], TRAN_VUOT)
            if can and getattr(kho, "khoa_nha_theo_id", None) is not None:
                # SRS-5.1zzzzzzz278 (chat 28/10: 146 Trần Bình Trọng hai tin của hai người rao — tin thứ hai được báo như "căn mới" sau khi khách
                # đã nghe căn thứ nhất): căn trùng nhà (số nhà + đường + phường) với căn đã giới thiệu / đã báo / đã chê thì không báo.
                khoa = kho.khoa_nha_theo_id([str(c.get("id")) for c in can] + [str(i) for i in da if i])
                can = bo_can_trung_nha(can, khoa, {khoa[str(i)] for i in da if i and khoa.get(str(i))})
            if can:
                break
        if not can:
            continue
        tt = getattr(kho, "trang_thai_zalo", None)
        if tt is not None and tt(zalo)[0] == SO_TU_VAN:
            continue   # SRS-5.1zzzzzzz560: số tư vấn đã tắt có chủ đích — khách chỉ kết bạn số đó thì tin không tới, thử lại mỗi vòng là vô ích
        c = can[0]
        xh = xung_ho_cua(k["zalo_user_id"]) if xung_ho_cua else "unknown"   # str, hoặc (cách xưng, tên trợ lý) — SRS-5.1zzzzzzz214
        xh, ten = (xh if isinstance(xh, tuple) else (xh, None))
        nhan = str((getattr(lead, "fields", {}) or {}).get("nhu_cau") or "").strip() if len(cac_bo) > 1 else ""
        tin = viet_tin(c, xh, lead, kieu=len(mine) % SO_KIEU, ten=ten, nhan=nhan or None)
        # Giữ chỗ TRƯỚC khi gửi: hai lượt chạy chồng nhau không báo đúp (khoá duy nhất khách + tin cho kind `match`). Gửi hụt thì xoá để thử lại.
        try:
            giu = kho._post("reminders", {"kind": "match", "buyer_id": bid, "listing_id": c["id"], "due_at": _iso(bay_gio),
                                          "status": "sent", "sent_at": _iso(bay_gio), "note": f"#{c.get('code')}", "noi_dung_gui": tin})
        except Exception as e:  # noqa: BLE001 — trùng khoá hoặc mạng: bỏ khách này, lượt sau xét lại
            log.info("bao_can_moi: không giữ chỗ được (%s) cho %s", type(e).__name__, bid)
            continue
        ok = False
        try:
            ok = gui(k["zalo_user_id"], tin, k.get("name"), c, anh_cua_can(kho, c.get("code")))
        except Exception as e:  # noqa: BLE001
            log.warning("bao_can_moi: gửi hụt (%s)", type(e).__name__)
        if not ok:
            hut += 1
            if giu and giu[0].get("id"):
                try:
                    kho._request("DELETE", f"reminders?id=eq.{giu[0]['id']}")
                except Exception as e:  # noqa: BLE001
                    log.warning("bao_can_moi: không gỡ được dòng giữ chỗ (%s)", type(e).__name__)
            continue
        ra.append({"buyer_id": bid, "listing_id": c["id"], "code": c.get("code"), "vuot": c.get("_vuot_ngan_sach")})
        da_bao.append({"buyer_id": bid, "listing_id": c["id"], "created_at": _iso(bay_gio)})
    return ra


def can_da_gioi_thieu(kho: Any, hoi: list[dict], bay_gio: datetime) -> dict[str, set[str]]:
    """buyer_id → id các căn bot ĐÃ dán link trong chat của khách đó (30 ngày) — SRS-5.1zzzzzzz177 (24/10: tin báo 8 giờ sáng gửi lại SEED0044
    bot vừa giới thiệu lúc 1 giờ, khách thấy bot "quên"). Lỗi đọc → rỗng (thà báo trùng một căn còn hơn câm cả vòng)."""
    ht_buyer = {r["id"]: r["buyer_id"] for r in hoi if r.get("id") and r.get("buyer_id")}
    if not ht_buyer:
        return {}
    try:
        tin = kho._get(f"messages?conversation_id=in.({','.join(_q(i) for i in list(ht_buyer)[:200])})&sender=eq.bot"
                       f"&body=like.{_q('*/nha-dat/*')}&created_at=gte.{_q(_iso(bay_gio - timedelta(days=KHACH_NHAN_TRONG_NGAY)))}"
                       f"&select=conversation_id,body&limit=1000")
    except Exception as e:  # noqa: BLE001
        log.warning("bao_can_moi: đọc tin đã giới thiệu lỗi (%s)", type(e).__name__)
        return {}
    ma_theo_ht: dict[str, set[str]] = {}
    for t in tin:
        for m in _LINK_CAN.finditer(t.get("body") or ""):
            ma_theo_ht.setdefault(t.get("conversation_id"), set()).add(m.group(1).upper())
    ma_all = sorted(set().union(*ma_theo_ht.values())) if ma_theo_ht else []
    if not ma_all:
        return {}
    try:
        dong = kho._get(f"listings?code=in.({','.join(_q(m) for m in ma_all[:200])})&select=id,code")
    except Exception as e:  # noqa: BLE001
        log.warning("bao_can_moi: tra id căn đã giới thiệu lỗi (%s)", type(e).__name__)
        return {}
    id_theo_ma = {str(d["code"]).upper(): d["id"] for d in dong if d.get("code") and d.get("id")}
    ra: dict[str, set[str]] = {}
    for ht, mas in ma_theo_ht.items():
        bid = ht_buyer.get(ht)
        if bid:
            ra.setdefault(bid, set()).update(id_theo_ma[m] for m in mas if m in id_theo_ma)
    return ra


def _den_luc(s: Any) -> datetime:
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
