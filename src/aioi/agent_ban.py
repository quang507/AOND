"""Vòng agent phía BÁN — B2 bước 2 (chủ dự án 30/10/2026: "làm nốt b2 nhưng vẫn lưu các hàm để dễ gọi").

Lượt viết lời cho người rao không nhét sẵn các khối DỮ LIỆU vào prompt mọi lượt (rổ hàng, bộ nhớ dự án, giá khách đã gửi) — prompt chỉ còn MỘT
dòng báo có dữ liệu gì, model tự gọi công cụ tra khi cần. Thân công cụ là CHÍNH các hàm khối cũ của engine (`_basket_block`,
`_project_memory_block`, `_seller_price_block`) — không viết lại. Dự án có bảng căn thì kèm luôn bộ
công cụ kho dự án cũ (`_inventory_tools` / `_exec_tool`). Bóc tách ô vẫn là Haiku + cổng bằng chứng như cũ (không đổi tiền mỗi lượt).

Bổ sung bộ công cụ Function Calling cho luồng Ký gửi / Bán (SRS-5.1zzzzzzz390):
- dinh_gia_tham_khao: tra cứu khoảng giá thị trường/định giá sơ bộ (AVM) theo khu vực, đường, dự án và loại hình.
- kiem_tra_phap_ly_so: tra cứu điều kiện pháp lý, sổ đỏ/sổ hồng, thế chấp ngân hàng, chưa hoàn công, vi bằng theo Luật Đất đai 2024.
- tinh_phi_moi_gioi: tính phí môi giới minh bạch (bán 1%, thuê 0.75 tháng), khẳng định chính sách "Chỉ thu khi giao dịch thành công — 0 đồng trước".
- tinh_thue_phi, tinh_vay_tra_gop (SRS-5.1zzzzzzz557): số tiền thuế phí sang tên và khoản vay của người mua, theo giá căn đang nói.

Có trần như phía mua: tối đa `MAX_VONG` lần gọi model, ngừng tra sau `HAN_GIAY` giây; hết trần mà chưa có lời thì viết lời thường kèm kết quả đã
tra. Chạy cho mọi người bán (công tắc AGENT_BAN gỡ ở Đợt 8)."""
from __future__ import annotations

import logging
import time
from typing import Any

log = logging.getLogger(__name__)

MAX_VONG = 3        # lần gọi model tối đa trong một lượt (2 lượt tra + lời cuối) — cùng trần phía mua
HAN_GIAY = 25.0     # trần lõi 40 s, bridge chờ 90 s
TRAN_KET_QUA = 6000

HUONG_DAN = (
    "\n\n=== CÔNG CỤ TRA (chỉ ĐỌC) ===\n"
    "Lượt chỉ hỏi một ô tin thì khỏi tra. Chỉ nói điều kết quả tra ghi, không ra thì nói chưa có; không viết 'để em tra'. Khách không chỉ "
    "rõ căn nào trong các căn đã gửi thì hỏi lại (nêu địa chỉ), không tự nhận căn; không dùng chữ \"rổ\".\n"
)

CONG_CU: list[dict[str, Any]] = [
    {"name": "ro_hang", "description": "Danh sách các căn khách (người rao) đã gửi (căn nào đang nói tới).",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "bo_nho_du_an", "description": "Bộ nhớ dự án của căn đang nói: thông tin chung, mẫu nhà, tài liệu phân lô / bảng giá đã có.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "gia_da_gui", "description": "Giá các căn khách (người rao) đã gửi — từ bảng giá và các căn khách đã gửi.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "tra_du_an", "description": "Thông tin một dự án trong kho chung theo tên (chủ đầu tư, pháp lý, tiện ích, mẫu nhà).",
     "input_schema": {"type": "object", "properties": {"ten": {"type": "string"}}, "required": ["ten"]}},
    {"name": "du_an_trong_khu", "description": "Các dự án trong kho chung ở một quận / phường / con đường (ghi tên đầy đủ, có dấu).",
     "input_schema": {"type": "object", "properties": {"khu": {"type": "string"}}, "required": ["khu"]}},
    {"name": "dinh_gia_tham_khao",
     "description": "Định giá sơ bộ / tra cứu giá thị trường tham khảo (AVM) theo khu vực (quận/huyện/tỉnh, phường, đường hoặc dự án), loại hình BĐS và diện tích. Trả về đơn giá m² đất/nhà tham khảo và dải giá gợi ý ±10% để chủ nhà cân đối khi ký gửi bán/cho thuê. Gọi khi khách hỏi giá thị trường khu này bao nhiêu, giá họ đưa cao hay thấp, hoặc nhờ định giá.",
     "input_schema": {
         "type": "object",
         "properties": {
             "khu_vuc": {"type": "string", "description": "Quận/huyện/tỉnh (VD: 'Quận 7', 'Bình Thạnh', 'Thủ Đức', 'Nhà Bè')"},
             "phuong": {"type": "string", "description": "Phường/xã (VD: 'Tân Phong', 'Phường 25')"},
             "duong": {"type": "string", "description": "Tên đường (VD: 'Nguyễn Thị Thập')"},
             "du_an": {"type": "string", "description": "Tên chung cư / dự án nếu có"},
             "loai_hinh": {"type": "string", "description": "Loại hình: nha_pho, can_ho, dat_nen, biet_thu, kho_xuong, mat_bang..."},
             "dien_tich": {"type": "number", "description": "Diện tích m² (đất hoặc sàn)"},
             "gia_chu_dinh_ban": {"type": "number", "description": "Mức giá khách đang định rao bán/cho thuê (VND) để đối chiếu nếu có"},
             "deal": {"type": "string", "enum": ["ban", "thue"], "description": "ban (bán) hoặc thue (cho thuê)"}
         }
     }},
    {"name": "kiem_tra_phap_ly_so",
     "description": "Tra cứu quy định pháp lý, điều kiện giao dịch và thủ tục sang tên sổ đỏ/sổ hồng cho người gửi bán (sổ riêng, sổ chung, chưa hoàn công, nhà mua bằng vi bằng, đang thế chấp ngân hàng, nhà thừa kế/đồng sở hữu, quy hoạch lộ giới, hồ sơ cần chuẩn bị). Trả về căn cứ pháp lý theo Luật Đất đai 2024 và Luật Công chứng 2024.",
     "input_schema": {
         "type": "object",
         "properties": {
             "chu_de": {"type": "string", "description": "Chủ đề pháp lý cần tra (VD: 'chua_hoan_cong', 'nha_the_chap', 'so_do_so_hong', 'vi_bang', 'ho_so_ban_nha', 'thue_phi_sang_ten', 'quy_hoach_lo_gioi', 'tai_san_chung_vo_chong')"},
             "chi_tiet": {"type": "string", "description": "Câu hỏi cụ thể hoặc mô tả giấy tờ của khách"}
         },
         "required": ["chu_de"]
     }},
    {"name": "tinh_phi_moi_gioi",
     "description": "Tính phí môi giới khi khách hỏi chi phí dịch vụ / hoa hồng / bán được thì mất bao nhiêu (chỉ thu khi giao dịch thành công).",
     "input_schema": {
         "type": "object",
         "properties": {
             "gia_vnd": {"type": "number", "description": "Giá bán hoặc tiền thuê / tháng (VND)"},
             "vai_nguoi_gui": {"type": "string", "enum": ["chu_nha", "moi_gioi"], "description": "chủ nhà hay môi giới"},
             "loai_giao_dich": {"type": "string", "enum": ["ban", "thue"], "description": "bán hay cho thuê"}
         }
     }},
    {"name": "tra_cuu_phong_thuy",
     "description": "Tra cứu phong thủy Bát Trạch: Cung phi, Can chi, hướng hợp mệnh, đánh giá hướng nhà chủ nhà đang gửi bán hoặc cách hóa giải hướng khi khách chê.",
     "input_schema": {
         "type": "object",
         "properties": {
             "nam_sinh": {"type": "integer", "description": "Năm sinh gia chủ"},
             "gioi_tinh": {"type": "string", "description": "'nam' hoặc 'nu'"},
             "huong_nha": {"type": "string", "description": "Hướng nhà/ban công"}
         },
         "required": ["nam_sinh"]
     }},
    {"name": "tham_dinh_quy_hoach",
     "description": "Thẩm định quy hoạch lộ giới hẻm/đường và chức năng sử dụng đất cho căn nhà chủ đang gửi bán theo Quyết định 56/2021/QĐ-UBND TP.HCM.",
     "input_schema": {
         "type": "object",
         "properties": {
             "dia_chi": {"type": "string", "description": "Địa chỉ căn nhà"},
             "quan_huyen": {"type": "string", "description": "Quận/huyện"},
             "nho_tra_giup": {"type": "boolean", "description": "true CHỈ KHI khách NHỜ bên em tra giúp quy hoạch của chính căn / thửa đất đó (\"em tra giúp anh\", \"kiểm tra giùm\"); khách chỉ hỏi kiến thức chung hay hỏi cách tra thì bỏ trống"}
         },
         "required": ["dia_chi"]
     }},
    {"name": "goi_y_dam_phan",
     "description": "Gợi ý chiến lược giữ giá, biên độ thương lượng và mức bớt lộc khi người bán hỏi nên bớt cho khách mua bao nhiêu là hợp lý.",
     "input_schema": {
         "type": "object",
         "properties": {
             "gia_vnd": {"type": "number", "description": "Giá bán đang rao"},
             "loai_hinh": {"type": "string", "description": "Loại hình BĐS"},
             "khu_vuc": {"type": "string", "description": "Khu vực BĐS"}
         },
         "required": ["gia_vnd"]
     }},
    # SRS-5.1zzzzzzz557: hai công cụ tính tiền vốn chỉ gắn phía mua — cùng hàm tính, khác chỗ lấy giá (căn người rao đang nói thay cho mã căn).
    {"name": "tinh_thue_phi",
     "description": "Tính SỐ TIỀN thuế, phí sang tên khi BÁN (thuế TNCN bên bán, trước bạ, công chứng, đăng bộ) và bên nào chịu. Không phải phí môi giới.",
     "input_schema": {
         "type": "object",
         "properties": {
             "gia_vnd": {"type": "number", "description": "Giá bán (VND); bỏ trống thì lấy giá căn đang nói"},
             "can_duy_nhat": {"type": "boolean", "description": "true CHỈ KHI khách nói đây là nhà đất duy nhất của mình"}
         }
     }},
    {"name": "tinh_vay_tra_gop",
     "description": "Khách hỏi người mua căn này vay ngân hàng được bao nhiêu, cần vốn bao nhiêu, mỗi tháng trả bao nhiêu, lãi suất vay tham khảo.",
     "input_schema": {
         "type": "object",
         "properties": {
             "gia_vnd": {"type": "number", "description": "Giá bán (VND); bỏ trống thì lấy giá căn đang nói"},
             "ty_le_vay": {"type": "number", "description": "Tỷ lệ vay (mặc định 0.7)"},
             "so_nam": {"type": "integer", "description": "Số năm vay (mặc định 20)"},
             "lai_suat_nam": {"type": "number", "description": "Lãi %/năm (mặc định 7.5)"}
         }
     }}
]
_TEN = {c["name"] for c in CONG_CU}

def cong_cu_fda() -> list[dict[str, Any]]:
    """Công cụ FDA được dùng trong lượt chat: đủ mọi công cụ đọc / tra (SRS-5.1zzzzzzz551, chủ dự án 26/11 "bật hết" — đảo phần "FDA
    không tra trong lượt, hẹn BOA nhắn lại" của SRS-5.1zzzzzzz526). Định giá / gợi ý đàm phán là bảng ước lượng: kết quả tự ghi "tham khảo"."""
    return list(CONG_CU)


def _khoi(engine: Any, conv: Any, project: Any, ten: str, vao: dict[str, Any] | None = None) -> str:
    """Thân công cụ = hàm khối cũ của engine + các công cụ định giá, pháp lý và phí môi giới."""
    vao = vao or {}
    if ten == "ro_hang":
        return engine._basket_block(conv)
    if ten == "bo_nho_du_an":
        return engine._project_memory_block(project, conv)
    if ten == "gia_da_gui":
        return engine._seller_price_block(conv)
    if ten in ("tra_du_an", "du_an_trong_khu"):   # SRS-5.1zzzzzzz497: cùng kho, cùng hàm khối với bên mua
        from . import du_an_mua
        kho = getattr(engine, "_convstore", None)
        chu = str(vao.get("ten") or vao.get("khu") or "").strip()
        if not chu:
            return "Thiếu tên dự án / khu."
        if ten == "du_an_trong_khu":
            if getattr(kho, "du_an_theo_khu", None) is None:
                return "Chưa tra được kho dự án."
            return du_an_mua.khoi_du_an_khu({"khu": chu, "ds": kho.du_an_theo_khu(chu)}, ben="ban")
        if getattr(kho, "tra_du_an", None) is None:
            return "Chưa tra được kho dự án."
        nghia = getattr(getattr(engine, "_dia_danh", None), "du_an_theo_nghia", None)
        return du_an_mua.khoi_du_an(kho.tra_du_an(chu, theo_nghia=nghia) if nghia else kho.tra_du_an(chu), ben="ban")
    if ten == "dinh_gia_tham_khao":
        from .dinh_gia import dinh_gia_tham_khao_tool
        return dinh_gia_tham_khao_tool(engine, conv, project, vao)
    if ten == "kiem_tra_phap_ly_so":
        from .dinh_gia import kiem_tra_phap_ly_so_tool
        return kiem_tra_phap_ly_so_tool(vao)
    if ten == "tinh_phi_moi_gioi":
        from .dinh_gia import tinh_phi_moi_gioi_tool
        return tinh_phi_moi_gioi_tool(conv, vao, engine)
    if ten == "tra_cuu_phong_thuy":
        from . import phong_thuy
        nam = int(vao.get("nam_sinh") or 0)
        if not nam:
            return "Cần cung cấp năm sinh của gia chủ để tra cứu phong thủy."
        gt = str(vao.get("gioi_tinh") or "nam")
        huong = vao.get("huong_nha")
        return phong_thuy.dinh_dang_phong_thuy_chat(nam, gioi_tinh=gt, huong_nha=huong or None)
    if ten == "tham_dinh_quy_hoach":
        from . import quy_hoach
        dc = str(vao.get("dia_chi") or "")
        if not dc:
            return "Cần cung cấp địa chỉ hoặc tên đường để thẩm định quy hoạch."
        qh = str(vao.get("quan_huyen") or "")
        da_bao = bool(vao.get("nho_tra_giup")) and quy_hoach.nho_admin_tra(conv, dc, qh)   # SRS-5.1zzzzzzz503
        return quy_hoach.tra_cuu_quy_hoach_lo_gioi(dc, quan_huyen=qh, da_bao_admin=da_bao)
    if ten == "goi_y_dam_phan":
        from . import dam_phan
        gia_vnd = int(vao.get("gia_vnd") or 0)
        if not gia_vnd:
            return "Cần cung cấp giá rao (gia_vnd) để gợi ý khoảng giá đàm phán."
        lh = str(vao.get("loai_hinh") or "nha_pho")
        kv = str(vao.get("khu_vuc") or "")
        return dam_phan.goi_y_khoang_gia_dam_phan(gia_vnd, loai_hinh=lh, khu_vuc=kv, nguoi_hoi="ban")
    if ten in ("tinh_thue_phi", "tinh_vay_tra_gop"):
        from . import tai_chinh, thue_phi
        from .dinh_gia import gia_can_dang_noi
        gia_vnd = int(vao.get("gia_vnd") or 0)
        if gia_vnd <= 0:
            if getattr(getattr(conv, "prop", None), "is_rental", False):   # giá căn cho thuê là tiền thuê / tháng, không phải giá chuyển nhượng
                return ("Căn đang nói là căn CHO THUÊ — không có thuế phí sang tên, không có khoản vay mua. Khách hỏi thuế cho thuê thì tra "
                        "`kiem_tra_phap_ly_so`; khách hỏi trường hợp bán thì cần giá bán.")
            gia_vnd = gia_can_dang_noi(conv, engine)
        if ten == "tinh_thue_phi":
            if gia_vnd <= 0:
                return "Chưa có giá bán nên chưa tính ra tiền — khách cho biết giá thì tính được."
            return thue_phi.dinh_dang_thue_phi_chat(gia_vnd, can_duy_nhat=vao.get("can_duy_nhat") is True)
        tham_khao = tai_chinh.khoi_tai_chinh().strip()
        if gia_vnd <= 0:
            return tham_khao + "\n(Chưa có giá bán nên chưa tính trả góp — khách cho biết giá thì tính được.)"
        return tham_khao + "\n\n" + tai_chinh.dinh_dang_vay_chat(
            gia_vnd, ty_le_vay=float(vao.get("ty_le_vay") or 0.7), so_nam=int(vao.get("so_nam") or 20),
            lai_suat_nam=float(vao.get("lai_suat_nam") or 7.5))
    return ""


def goi_y(engine: Any, conv: Any, project: Any) -> str:
    """MỘT dòng cho model biết lượt này có dữ liệu gì để tra (không có gì thì rỗng — model khỏi gọi công cụ thừa)."""
    co = [ten for ten in ("ro_hang", "bo_nho_du_an", "gia_da_gui") if _khoi(engine, conv, project, ten).strip()]
    if getattr(conv, "hoi_ve_luot", None) == "dinh_gia":   # SRS-5.1zzzzzzz551: chủ hỏi giá → khối định giá giao cho công cụ tra
        co.append("dinh_gia_tham_khao")
    return ("\nDỮ LIỆU CÓ THỂ TRA lượt này: " + ", ".join(co) + " (gọi công cụ cùng tên khi cần).\n") if co else ""


def chay(engine: Any, conv: Any, project: Any, system: str, max_tokens: int) -> tuple[str, str]:
    """Một lượt trả lời có công cụ. Trả (lời gửi khách, khối kết quả đã tra để các lần soát / gọi lại của lượt dùng tiếp)."""
    from .engine import _AGENT_TOOL_GUIDE
    from .llm.base import RANH_GIOI_CACHE
    kho_du_an = project is not None and bool(getattr(project, "units", None))
    huong_dan = HUONG_DAN + (_AGENT_TOOL_GUIDE if kho_du_an else "")
    he = system.replace(RANH_GIOI_CACHE, huong_dan + RANH_GIOI_CACHE, 1) if RANH_GIOI_CACHE in system else system + huong_dan
    cong_cu = cong_cu_fda() + (engine._inventory_tools() if kho_du_an else [])
    tin: list[dict] = [{"role": m.role, "content": m.content} for m in conv.messages()]
    ket: list[str] = []
    da_goi: list[str] = []
    loi = ""
    bat_dau = time.monotonic()
    for vong in range(MAX_VONG):
        turn = engine._provider.converse(he, tin, cong_cu, max_tokens=max_tokens)
        if turn.stop_reason == "du_phong":
            # Claude lỗi → model dự phòng (Gemini / Groq) không gọi được công cụ và prompt đã bỏ các khối dữ liệu: bỏ lời đó, viết lại như
            # đường cũ với ĐỦ khối (cùng hàm khối) — không để lượt dự phòng mù rổ hàng / bảng giá.
            them = "".join(_khoi(engine, conv, project, t) for t in ("ro_hang", "bo_nho_du_an", "gia_da_gui"))
            log.warning("Agent bán: dự phòng không gọi công cụ — viết lại với đủ khối dữ liệu")
            return engine._provider.reply(system + them, conv.messages(), max_tokens=max_tokens).strip(), them
        if not turn.tool_calls:
            loi = (turn.text or "").strip()   # lời cuối — chữ ở lượt có gọi công cụ KHÔNG gửi khách
            break
        if vong == MAX_VONG - 1 or time.monotonic() - bat_dau > HAN_GIAY:
            break
        tin.append({"role": "assistant", "content": turn.assistant_content})
        kq = []
        for c in turn.tool_calls:
            da_goi.append(c.name)
            try:
                r = (_khoi(engine, conv, project, c.name, c.input or {}).strip() or "Không có dữ liệu này.") if c.name in _TEN else \
                    engine._exec_tool(conv, project, c) if kho_du_an else "Không rõ công cụ."
            except Exception as e:  # noqa: BLE001 — tra lỗi thì nói thật, lượt vẫn trả lời
                log.warning("Agent bán: công cụ %s lỗi: %s", c.name, type(e).__name__)
                r = "Tra lỗi — nói thật là em chưa tra được, không đoán."
            r = r[:TRAN_KET_QUA]
            ket.append(f"[{c.name}] {r}")
            kq.append({"type": "tool_result", "tool_use_id": c.id, "content": r})
        tin.append({"role": "user", "content": kq})
    them = ("\n\n=== KẾT QUẢ EM VỪA TRA (hệ thống tra, không phải khách nói) ===\n" + "\n".join(ket) + "\n") if ket else ""
    if not loi:
        loi = engine._provider.reply(system + them, conv.messages(), max_tokens=max_tokens).strip()
    # Một dòng mỗi lượt để đo vòng / độ trễ (không in lời khách, không in kết quả tra).
    log.warning("Agent bán: công_cụ=%s giây=%.1f", ",".join(da_goi) or "-", time.monotonic() - bat_dau)
    return loi, them
