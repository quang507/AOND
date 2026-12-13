"""Việc của lượt phía bán — MỘT việc, code quyết (kế hoạch bước 2B, SRS-5.1zzzzzzz314).

Hàm thuần: đọc ảnh chụp trạng thái lượt (`TrangThaiLuot`, engine dựng) và trả về đúng một `Viec`. Thứ tự ưu tiên CHỈ đặt ở đây.
Từ Đợt 4 (SRS-5.1zzzzzzz328) engine DÙNG kết quả: khối hỏi nằm trong `bo` bị gỡ khỏi prompt (và cờ "đã hỏi" của nó trả lại), nên mỗi
lượt chỉ còn MỘT câu hỏi. `conv.y_luot["_viec"]` / `["_khoi"]` (khối còn lại sau khi gỡ) ghi lại để `engine._o_duoc_hoi` biết ô nào được hỏi.
"""
from __future__ import annotations

from dataclasses import dataclass, field

# Khối mà engine ghép vào prompt kèm lời dặn HỎI khách (mỗi khối tự nhận là câu hỏi của lượt). Hai khối trở lên cùng bật = lệch.
KHOI_HOI = frozenset({"hoi_trung_ten", "chua_ro_can", "tach_ban_thue", "hoi_du_an", "mat_tien", "hoi_coc", "hoi_sau_dang",
                      "xin_sao", "hoi_o", "hoi_phap_ly", "so_lech"})


@dataclass(frozen=True)
class TrangThaiLuot:
    """Những gì code đã biết trước khi viết lời. `pha`: "ngoai_vung" | "thu_thap" | "trinh_nhap" | "sau_nhap". `khoi`: tên khối engine bật."""
    pha: str
    next_field: str | None = None
    khoi: tuple[str, ...] = ()
    hoi_ve: str | None = None          # phi | uy_tin | link_web | tinh_hinh_ban | kha_nang_ban | dinh_gia | diem_tin (AI đọc theo nghĩa)
    muon_dang: bool = False            # khách bảo đăng / rao (lại) — nghĩa cụ thể do trạng thái quyết
    thieu_toi_thieu: bool = False      # chưa đủ ô tối thiểu để ra bản nháp (loại · vị trí · giá)
    da_co_nhap: bool = False           # đã trình bản nháp 📋
    trang_thai: str = ""               # trạng thái tin hiện tại ("đang bán", "ẩn", "đã cọc"…)
    duyet: str | None = None           # dong_y | khong_dong_y | None
    yeu_cau_viet: bool = False         # khách dặn cách viết bản tin


@dataclass(frozen=True)
class Viec:
    ten: str
    o: str | None = None
    bo: tuple[str, ...] = field(default=())   # khối hỏi đang bật mà việc này không dùng (chỗ lệch với engine)


def viec_luot(t: TrangThaiLuot) -> Viec:
    """MỘT việc cho lượt. Thứ tự: ngoài vùng > cần người > câu khách hỏi (pháp lý, ngoài việc, phí / uy tín / link…) > đăng / rao lại
    > dữ kiện hệ thống cần hỏi lại (căn nào, tên dự án) > việc của pha (trình nháp; sau nháp: sửa / đăng / hỏi sau; thu thập: hỏi một ô)."""
    k = set(t.khoi)
    v = _chon(t, k)
    return Viec(v.ten, v.o, tuple(sorted((k & KHOI_HOI) - {v.ten} - _KHOI_CUA.get(v.ten, set()))))


# Khối mà một việc dùng lại (không tính là lệch): việc "hoi_o" của ô giá khi vừa tách bán / thuê là chính khối tach_ban_thue.
_KHOI_CUA = {"hoi_du_an": {"hoi_du_an"}, "xac_nhan_mat_tien": {"mat_tien"}, "hoi_can_nao": {"chua_ro_can"},
             "hoi_trung_ten": {"hoi_trung_ten"}, "hoi_coc": {"hoi_coc"}, "hoi_sau_dang": {"hoi_sau_dang"}, "xin_sao": {"xin_sao"},
             "hoi_gia_tin_moi": {"tach_ban_thue"}, "hoi_phap_ly": {"hoi_phap_ly"}, "xac_nhan_so": {"so_lech"}}


def _chon(t: TrangThaiLuot, k: set[str]) -> Viec:
    if t.pha == "ngoai_vung":
        return Viec("ngoai_vung")
    if "can_nguoi" in k:
        return Viec("can_nguoi")
    for khoi in ("phap_ly", "ngoai_viec"):
        if khoi in k:
            return Viec("tra_loi", khoi)
    if t.hoi_ve:
        return Viec("tra_loi", t.hoi_ve)
    if t.muon_dang:   # "đăng đi" / "rao lại": căn đang ẩn → rao lại căn; chưa có bản nháp → trình nháp; có rồi → gửi lại bản tin
        if t.trang_thai == "ẩn":
            return Viec("doi_trang_thai", "rao")
        if t.da_co_nhap:
            return Viec("gui_lai_ban_tin")
        return Viec("hoi_o", t.next_field) if t.thieu_toi_thieu and t.next_field else Viec("trinh_nhap")
    if "chua_ro_can" in k:
        return Viec("hoi_can_nao")
    if "hoi_trung_ten" in k:
        return Viec("hoi_trung_ten")
    if t.pha == "sau_nhap" and t.duyet == "dong_y" and not t.yeu_cau_viet:
        # Lượt duyệt bản nháp: việc là đăng tin, câu hỏi của lượt là câu phí đi kèm (SRS-5.1zzzzzzz81 / 103). SRS-5.1zzzzzzz435 (bắn thử 12/11):
        # câu giấy tờ xếp trên lượt này thì lượt mang hai câu hỏi, model giữ câu phí, cờ "đã hỏi" vẫn ghi — câu giấy tờ mất hẳn.
        return Viec("dang_tin")
    if "hoi_phap_ly" in k and t.pha != "trinh_nhap":   # SRS-5.1zzzzzzz426: hỏi giấy tờ ở lượt kế khi chủ vừa nói (lượt duyệt đã xét ở trên)
        return Viec("hoi_phap_ly")
    if "tin_dang_hien_ngoai_chat" in k:   # tin tạo ngoài chat đang hiển thị: không phải câu hỏi — câu hỏi sau đăng (cọc, hỏi thêm, sao) vẫn được hỏi
        for khoi in ("hoi_coc", "hoi_sau_dang", "xin_sao"):
            if khoi in k:
                return Viec(khoi)
        return Viec("cap_nhat_tin_dang_hien")
    if t.pha == "trinh_nhap":
        return Viec("trinh_nhap")
    if t.pha == "sau_nhap":
        if t.yeu_cau_viet:
            return Viec("sua_nhap")
        if t.duyet == "dong_y":
            return Viec("dang_tin")
        for khoi in ("hoi_coc", "hoi_sau_dang", "xin_sao"):
            if khoi in k:
                return Viec(khoi)
        return Viec("chot")
    # thu thập
    if "tach_ban_thue" in k:
        return Viec("hoi_gia_tin_moi")
    if "hoi_du_an" in k:
        return Viec("hoi_du_an")
    if "so_lech" in k:   # SRS-5.1zzzzzzz500: số liệu của căn tự mâu thuẫn — hỏi cho khớp trước khi hỏi ô kế
        return Viec("xac_nhan_so")
    if "mat_tien" in k:
        return Viec("xac_nhan_mat_tien")
    if t.next_field:
        return Viec("hoi_o", t.next_field)
    return Viec("chot")
