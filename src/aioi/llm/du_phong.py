"""Đường dự phòng khi Claude hỏng (SRS-5.1zzzzzzz117). 21/10/2026 tài khoản Anthropic hết số dư lúc 10:14 UTC — từ đó mọi lượt trả lời là
câu giữ chỗ, bot câm với cả khách thật. Lê Quang: "cho key anthropic hết thì qua gemini, hết lun thì qua groq".

Claude vẫn là đường CHÍNH (chủ dự án: "Vẫn haiku"); chỉ khi lượt gọi Claude hỏng vì lỗi mà đổi model chữa được (hết số dư, quá nhịp,
quá tải, quá hạn, 5xx) mới đi tiếp Gemini rồi Groq — cùng prompt, cùng mọi bước kiểm của engine sau lượt model (bằng chứng trong lời
khách, hình thức, không bịa), engine không biết lượt đó đi đường nào. Lỗi khác (sai prompt, sai schema) ném lên như cũ: đổi model
không chữa được, nuốt đi là giấu chỗ hỏng.

Vòng công cụ (`converse`) chạy được trên Gemini (SRS-5.1zzzzzzz512): khối Claude (tool_use / tool_result, input_schema) dịch sang
`tools` / `tool_calls` / vai `tool` của giọng OpenAI rồi dịch ngược; chữ ký suy nghĩ Gemini 3 (`extra_content`) giữ theo id để gửi lại ở
vòng sau. Groq vẫn trả chữ không gọi công cụ (engine đọc bằng form). Công tắc `AIOI_CHI_GEMINI_DEN` bỏ qua hẳn Claude tới một ngày.

Gemini và Groq cùng nói giọng OpenAI (`/chat/completions`) — một đường gọi, hai nguồn. Bài học bot TypeScript cũ (gỡ 18/10, b2f2d44):
Gemini tính phần NGHĨ vào trần chữ → `reasoning_effort: "low"` + trần rộng; Groq (qwen) trả kèm `<think>` → `reasoning_format: "hidden"`
và vẫn cắt lại; model Groq không nhìn được ảnh; PDF chỉ Claude đọc. Groq / Gemini không có bộ nhớ tạm prompt → sổ ghi cache = 0.
"""
from __future__ import annotations

import base64
import contextvars
import json
import logging
import re
import time
import uuid
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .base import CHI_GEMINI, NGUON_LUOT, LLMProvider, LuotBiTuChoi, Message, ToolCall, ToolTurn, bo_ranh_gioi
from .claude import chuan_theo_schema

log = logging.getLogger(__name__)

URL_GEMINI = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
URL_GROQ = "https://api.groq.com/openai/v1/chat/completions"
# Claude báo hết số dư → bỏ qua Claude trong khoảng này (khỏi tốn một lượt gọi hỏng mỗi tin khách); hết khoảng thì thử lại.
NGHI_CLAUDE_GIAY = 300
# SRS-5.1zzzzzzz554 (audit 25/11 P1-18): Claude quá hạn / quá tải (529) cũng nghỉ — bản trước mỗi lần gọi trong lượt lại chờ Claude từ đầu
# (lượt 65–160 s). Hạn mỗi lần thử dự phòng không vượt ngân sách còn lại (`_han`); còn dưới HAN_TOI_THIEU_GIAY thì thôi thử.
NGHI_CLAUDE_CHAM_GIAY = 90
HAN_TOI_THIEU_GIAY = 5.0
_HET_DU_PHONG: contextvars.ContextVar[float | None] = contextvars.ContextVar("het_du_phong", default=None)
# SRS-5.1zzzzzzz133 (22/10/2026, Lê Quang: "rút ngắn đi"): theo dõi thật 13:36 — Claude hết số dư, một lượt khách mất hơn 4 phút vì
# vòng dự phòng thử từng khoá × từng model, mỗi lần chờ tới 30 s; bridge chỉ chờ 90 s nên lời bot không bao giờ tới Zalo. Nay: mỗi lần
# gọi tối đa HAN_MOT_LAN_GIAY, cả vòng dự phòng của MỘT lượt gọi model không quá NGAN_SACH_GIAY, và model nào quá hạn thì bỏ luôn các
# khoá còn lại của model đó (chậm là tại model / tải, không tại khoá).
HAN_MOT_LAN_GIAY = 15.0
NGAN_SACH_GIAY = 40.0
# Bản 2 (theo dõi tiếp 13:52): Gemini trả lời quá hạn ở CẢ HAI model → 2 × 20 s chạm ngân sách, Groq chưa bao giờ được thử; lượt thử lại
# nền cũng vậy → khách nhận câu xin lỗi. Nay model quá hạn NGHỈ một lúc (lượt sau đi thẳng model / nguồn kế), và hạn mỗi lần 15 s để hai
# lần quá hạn (30 s) vẫn còn chỗ cho Groq trong 40 s.
NGHI_MODEL_GIAY = 600.0
# Khi Gemini là đường CHÍNH (công tắc AIOI_CHI_GEMINI_DEN, SRS-5.1zzzzzzz514): bắn thử 16/11 một lần quá hạn 15 s làm model nghỉ 10 phút,
# model kế quá hạn nốt → cả đường sập, khách nhận câu giữ chỗ. Đường chính được chờ lâu hơn và model quá hạn chỉ nghỉ ngắn.
HAN_CHINH_GIAY = 30.0
NGAN_SACH_CHINH_GIAY = 70.0
NGHI_MODEL_CHINH_GIAY = 60.0
# Gemini 3 bắt gửi lại chữ ký suy nghĩ của lần gọi công cụ; lần gọi không do Gemini sinh (vòng bắt đầu ở Claude) dùng chữ ký bỏ kiểm này
# (tài liệu Gemini, "thought signatures").
CHU_KY_BO_KIEM = "skip_thought_signature_validator"
# Từ khoá JSON Schema cổng OpenAI của Gemini hay từ chối — bỏ trước khi gửi (công cụ của mình chỉ cần type / properties / enum / items).
_KHOA_SCHEMA_BO = ("additionalProperties", "$schema", "examples", "default", "title", "strict")


@dataclass
class Nguon:
    ten: str            # "Gemini" | "Groq"
    url: str
    khoa: list[str]     # nhiều khoá: khoá trước quá nhịp / hết hạn mức thì thử khoá sau
    models: list[str]   # nhiều model: model trước quá nhịp thì thử model sau
    nhin_anh: bool      # Groq: không


class LoiNguon(Exception):
    def __init__(self, msg: str, ma: int = 0):
        super().__init__(msg)
        self.ma = ma


def nen_doi_sang(e: BaseException) -> bool:
    """Lỗi đổi model chữa được: hết số dư / hạn mức, quá nhịp, quá tải, quá hạn, máy chủ lỗi. Cùng danh sách bot TS cũ (`nenDoiSang`)."""
    ma = int(getattr(e, "status_code", 0) or getattr(e, "ma", 0) or getattr(e, "code", 0) or 0)
    s = f"{type(e).__name__} {e}"
    return (isinstance(e, LuotBiTuChoi) or ma in (401, 402, 403, 429, 500, 502, 503, 504, 529)
            or bool(re.search(r"credit balance is too low|insufficient|quota|rate.?limit|overloaded|billing|timed? ?out|timeout"
                              r"|APIConnectionError|APITimeoutError|RateLimitError|InternalServerError", s, re.I)))


def _het_so_du(e: BaseException) -> bool:
    return bool(re.search(r"credit balance is too low|billing", str(e), re.I))


def _qua_han(e: BaseException) -> bool:
    """Lượt gọi nguồn dự phòng quá hạn chờ (urllib: URLError bọc socket.timeout, hoặc TimeoutError thẳng từ lúc đọc)."""
    ly_do = getattr(e, "reason", None)
    return isinstance(e, TimeoutError) or isinstance(ly_do, TimeoutError) or bool(re.search(r"timed? ?out", f"{e} {ly_do or ''}", re.I))


_KHUON_KHOA = re.compile(r"(key=)[^&\s\"']+|AIza[0-9A-Za-z_\-]{20,}|gsk_[0-9A-Za-z]{20,}|sk-ant-[0-9A-Za-z_\-]{20,}")


def _mo_ta_loi(e: BaseException) -> str:
    """Tên lớp lỗi + mã HTTP (nếu có) + 120 ký tự lời lỗi, đã che mọi chuỗi trông như khoá — SRS-5.1zzzzzzz543 (audit ECC P2-7): bản trước chỉ
    log tên lớp, mất mã HTTP (vụ Groq 403 18–23/11 chỉ thấy "LoiNguon")."""
    ma = getattr(e, "status_code", None) or getattr(e, "ma", None) or getattr(e, "code", None)
    chu = _KHUON_KHOA.sub(lambda m: (m.group(1) or "") + "***", str(e))[:120]
    return f"{type(e).__name__}{f' {ma}' if ma else ''}: {chu}"


def _bo_nghi(chu: str) -> str:
    """Model suy luận có lượt trả kèm đoạn nghĩ (bắt tại trận 10/09 ở bot cũ: "<think> Here's a thinking process…" tới tận chủ nhà)."""
    chu = re.sub(r"<think>.*?</think>", "", chu or "", flags=re.S | re.I)
    return re.sub(r"^.*?</think>", "", chu, flags=re.S | re.I).strip()


def _json_dau(chu: str) -> Any:
    """Giá trị JSON đầu tiên trong chữ model trả (bỏ ```json``` và chữ thừa)."""
    chu = _bo_nghi(chu)
    mo = min((i for i in (chu.find("{"), chu.find("[")) if i >= 0), default=-1)
    if mo < 0:
        raise ValueError("không có JSON")
    return json.JSONDecoder(strict=False).raw_decode(chu[mo:])[0]


class DuPhongProvider(LLMProvider):
    """Claude trước; lỗi đổi model chữa được thì Gemini rồi Groq. `goi` (thử nghiệm) thay đường HTTP."""

    def __init__(self, chinh: LLMProvider, nguon: list[Nguon], so: Any = None, goi: Any = None, chi_gemini_den: str | None = None):
        self._chinh = chinh
        self._chi_gemini_den = chi_gemini_den
        self._chu_ky: dict[str, Any] = {}   # id lần gọi công cụ Gemini → extra_content (chữ ký suy nghĩ) để gửi lại vòng sau
        self._nguon = [n for n in nguon if n.khoa and n.models]
        self._so = so
        self._goi_http = goi or self._http
        self._nghi_den = 0.0
        self._loi_nghi: BaseException | None = None
        self._bao_luc = 0.0
        self._bao_hong_luc: dict[str, float] = {}   # nguồn dự phòng → lần cuối ghi sổ "hỏng" (tiết chế 10 phút mỗi nguồn)
        self._nghi_model: dict[tuple[str, str], float] = {}   # (nguồn, model) quá hạn → bỏ qua tới mốc này

    # --- chọn đường -----------------------------------------------------------------------------

    def claude_het_tien(self) -> bool:
        """SRS-5.1zzzzzzz529 (audit 20/11 P0-6): Claude đang nghỉ vì HẾT SỐ DƯ → Gemini thực chất là đường chính, dùng hạn / ngân sách / nghỉ
        của đường chính (như công tắc AIOI_CHI_GEMINI_DEN). Trước đây hết công tắc (29/11) mà Claude chưa nạp tiền thì Gemini chạy hạn ngắn
        15 s, quá hạn nghỉ 10 phút — đúng cấu hình làm sập cả đường hôm 16/11."""
        return time.time() < self._nghi_den and _het_so_du(self._loi_nghi)

    def dang_chi_gemini(self, bay_gio: datetime | None = None) -> bool:
        """Công tắc `AIOI_CHI_GEMINI_DEN` còn hiệu lực: hôm nay (giờ VN) trước mốc. Mốc viết sai → coi như tắt (Claude chính)."""
        if not self._chi_gemini_den:
            return False
        try:
            moc = datetime.strptime(self._chi_gemini_den, "%Y-%m-%d").date()
        except ValueError:
            return False
        return ((bay_gio or datetime.now(timezone.utc)).astimezone(timezone.utc) + timedelta(hours=7)).date() < moc

    def _thu(self, viec: str, goi_chinh, goi_phu, can_anh: bool = False, chi_claude: bool = False):
        """`chi_claude`: lượt có PDF, nguồn dự phòng không đọc được (SRS-5.1zzzzzzz561)."""
        chi_gemini = NGUON_LUOT.get() == CHI_GEMINI   # SRS-5.1zzzzzzz239: lượt bắn thử — không gọi Claude, chỉ Gemini
        bo_claude = chi_gemini or self.dang_chi_gemini()   # công tắc SRS-512: bỏ Claude, vẫn còn Groq sau Gemini
        # SRS-5.1zzzzzzz561: Claude nghỉ vì CHẬM thì lượt PDF vẫn gọi Claude — bản trước một lượt chat chậm làm mọi khách mất đọc PDF 90 giây.
        dang_nghi = time.time() < self._nghi_den and not (chi_claude and not _het_so_du(self._loi_nghi))
        loi_chinh: BaseException | None = self._loi_nghi if dang_nghi else None
        if bo_claude:
            loi_chinh = None
        elif not dang_nghi:
            try:
                return goi_chinh()
            except Exception as e:  # noqa: BLE001 — chỉ đổi đường với lỗi đổi model chữa được; còn lại ném lên
                if not (self._nguon and nen_doi_sang(e)):
                    raise
                loi_chinh = e
                if _het_so_du(e):
                    self._nghi_den, self._loi_nghi = time.time() + NGHI_CLAUDE_GIAY, e
                elif _qua_han(e) or int(getattr(e, "status_code", 0) or 0) == 529:
                    self._nghi_den, self._loi_nghi = time.time() + NGHI_CLAUDE_CHAM_GIAY, e
        if chi_claude:   # thử Gemini / Groq chỉ ném ValueError và ghi sổ "Gemini hỏng" oan
            raise loi_chinh or ValueError("dự phòng chỉ đọc ảnh, không đọc PDF / tệp khác")
        loi = loi_chinh
        bat_dau = time.time()
        gemini_chinh = bo_claude or self.claude_het_tien()   # SRS-5.1zzzzzzz529: Claude hết tiền → Gemini dùng hạn của đường chính
        het = bat_dau + (NGAN_SACH_CHINH_GIAY if gemini_chinh else NGAN_SACH_GIAY)
        for n in self._nguon:
            if (can_anh and not n.nhin_anh) or (chi_gemini and n.ten != "Gemini"):
                continue
            for model in n.models:
                if time.time() < self._nghi_model.get((n.ten, model), 0.0):
                    continue   # model này vừa quá hạn — nghỉ, khỏi tốn thêm một lần chờ
                lan_qua_han = 0
                for khoa in n.khoa:
                    if het - time.time() < HAN_TOI_THIEU_GIAY:
                        log.warning("Dự phòng (%s): quá ngân sách thời gian — dừng, không thử tiếp", viec)
                        raise loi or RuntimeError("dự phòng quá ngân sách thời gian")
                    dau = _HET_DU_PHONG.set(het)
                    try:
                        kq = goi_phu(n, model, khoa)
                        self._bao(viec, n, model, loi_chinh, ghi_so=not bo_claude)
                        return kq
                    except Exception as e:  # noqa: BLE001
                        loi = e
                        log.warning("Dự phòng %s/%s (%s) hỏng: %s", n.ten, model, viec, _mo_ta_loi(e))
                        self._bao_hong(n, model, viec, e)
                        if not nen_doi_sang(e) and not isinstance(e, (ValueError, LoiNguon, urllib.error.URLError, OSError)):
                            raise
                        if _qua_han(e):
                            if het - time.time() < 1.0:
                                break   # quá hạn vì hết ngân sách, không tại model — không cho nghỉ
                            lan_qua_han += 1
                            if gemini_chinh and lan_qua_han < 2:
                                continue   # Gemini là đường chính (SRS-5.1zzzzzzz517): quá hạn một lần thì thử khoá kế, chưa cho model nghỉ
                            self._nghi_model[(n.ten, model)] = time.time() + (NGHI_MODEL_CHINH_GIAY if gemini_chinh else NGHI_MODEL_GIAY)
                            break   # model này chậm → khoá khác cũng chậm như vậy; sang model / nguồn kế
                    finally:
                        _HET_DU_PHONG.reset(dau)
        raise loi_chinh or loi or RuntimeError("không còn đường gọi model")

    def _bao(self, viec: str, n: Nguon, model: str, loi_chinh: BaseException | None, ghi_so: bool = True) -> None:
        """Mỗi lượt chạy dự phòng một dòng log (chỉ tên); sổ lỗi tối đa 10 phút một dòng — còi sức khoẻ biết đang chạy dự phòng.
        Lượt bắn thử chỉ-Gemini (SRS-5.1zzzzzzz239) không ghi sổ: Claude không hỏng, ghi là báo động giả (SRS-5.1zzzzzzz241)."""
        log.warning("Dự phòng: %s → %s/%s", viec, n.ten, model)
        if ghi_so and self._so is not None and time.time() - self._bao_luc > 600:
            self._bao_luc = time.time()
            ly_do = ("hết số dư" if _het_so_du(loi_chinh) else type(loi_chinh).__name__) if loi_chinh else "?"
            self._so.ghi_loi("du phong", f"Claude hỏng ({ly_do}) — đang trả lời bằng {n.ten}/{model}")

    def _bao_hong(self, n: Nguon, model: str, viec: str, e: BaseException) -> None:
        """SRS-5.1zzzzzzz543 (audit ECC P2-7): một nguồn dự phòng HỎNG cũng ghi sổ (mỗi nguồn tối đa 10 phút một dòng). Bản trước chỉ ghi khi
        dự phòng THÀNH CÔNG — Groq 403 suốt 18–23/11 không để lại dòng nào. Không bao giờ ném."""
        if self._so is None or time.time() - self._bao_hong_luc.get(n.ten, 0.0) <= 600:
            return
        self._bao_hong_luc[n.ten] = time.time()
        try:
            self._so.ghi_loi("du phong hong", f"{n.ten}/{model} ({viec}) hỏng: {_mo_ta_loi(e)}")
        except Exception as e2:  # noqa: BLE001
            log.warning("Dự phòng: ghi sổ hỏng lỗi (%s)", type(e2).__name__)

    # --- HTTP giọng OpenAI ----------------------------------------------------------------------

    def _http(self, n: Nguon, khoa: str, than: dict[str, Any], han: float) -> dict[str, Any]:
        # SRS-5.1zzzzzzz534 (23/11/2026): Groq đứng sau Cloudflare chặn User-Agent mặc định "Python-urllib" (HTTP 403, "error code: 1010") —
        # từ ít nhất 18/11 MỌI lượt gọi Groq dự phòng đều 403, Gemini hụt một nhịp là khách nhận câu giữ chỗ. Khoá vẫn tốt (thử 23/11: 200).
        req = urllib.request.Request(n.url, data=json.dumps(than).encode("utf-8"),
                                     headers={"Authorization": f"Bearer {khoa}", "Content-Type": "application/json",
                                              "User-Agent": "aond-core/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=han) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise LoiNguon(f"{n.ten} HTTP {e.code}", e.code) from None

    def _hoi(self, n: Nguon, model: str, khoa: str, system: str, tin: list[dict[str, Any]], max_tokens: int,
             schema: dict[str, Any] | None = None) -> str:
        system = bo_ranh_gioi(system)   # dấu cắt cache chỉ dành cho Claude (SRS-5.1zzzzzzz166)
        than: dict[str, Any] = {"model": model, "messages": [{"role": "system", "content": system}, *tin],
                                "max_completion_tokens": max(max_tokens, 900), "temperature": 0.6}
        if n.ten == "Groq":
            than["reasoning_format"] = "hidden"
        else:
            # SRS-5.1zzzzzzz536 (23/11/2026): "low" làm gemini-3.1-flash-lite suy nghĩ trước — đo cùng yêu cầu bước ghi: 28,2 / 7,7 / 2,2 s (sát hạn 30 s → quá hạn hai lần, model nghỉ, cả lượt rơi xuống Groq rồi câu giữ chỗ); "minimal": 1,2–1,3 s, vẫn gọi đúng công cụ.
            than["reasoning_effort"] = "minimal"
            than["max_completion_tokens"] = max(max_tokens, 1500)
        if schema is not None:
            than["response_format"] = {"type": "json_schema", "json_schema": {"name": "ket_qua", "schema": schema, "strict": False}}
        han = self._han(than)
        try:
            j = self._goi_http(n, khoa, than, han)
        except LoiNguon as e:
            if schema is None or e.ma != 400:
                raise
            # Schema của mình không theo khuôn strict của nguồn (ô tuỳ chọn, additionalProperties) → xin JSON bằng lời.
            than.pop("response_format", None)
            than["messages"][0] = {"role": "system", "content": system + "\n\nTRẢ VỀ DUY NHẤT MỘT JSON đúng schema sau, không chữ "
                                   "nào khác:\n" + json.dumps(schema, ensure_ascii=False)}
            j = self._goi_http(n, khoa, than, han)
        chu = str(((j.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
        self._ghi_so(n, model, j)
        return chu

    def _han(self, than: dict[str, Any]) -> float:
        tran = HAN_CHINH_GIAY if (NGUON_LUOT.get() == CHI_GEMINI or self.dang_chi_gemini() or self.claude_het_tien()) else HAN_MOT_LAN_GIAY
        han = min(tran, max(10.0, 8.0 + than["max_completion_tokens"] * 0.008))
        het = _HET_DU_PHONG.get()
        return han if het is None else max(1.0, min(han, het - time.time()))

    def _ghi_so(self, n: Nguon, model: str, j: dict[str, Any]) -> None:
        u = j.get("usage") or {}
        if self._so is not None and hasattr(self._so, "ghi_du_phong"):
            self._so.ghi_du_phong(f"{n.ten}:{model}", int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0))

    # --- vòng công cụ trên Gemini (SRS-5.1zzzzzzz512) ----------------------------------------------

    @staticmethod
    def _schema_gon(s: Any) -> Any:
        """Bỏ từ khoá schema Gemini từ chối; tên ô trong `properties` giữ nguyên (ô tên "title" / "default" vẫn là ô)."""
        if isinstance(s, dict):
            return {k: ({o: DuPhongProvider._schema_gon(x) for o, x in v.items()} if k == "properties" and isinstance(v, dict)
                        else DuPhongProvider._schema_gon(v)) for k, v in s.items() if k not in _KHOA_SCHEMA_BO}
        if isinstance(s, list):
            return [DuPhongProvider._schema_gon(v) for v in s]
        return s

    @staticmethod
    def _cong_cu_openai(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Công cụ Claude → `tools` giọng OpenAI. Công cụ máy chủ của Claude (web_search…, không có input_schema) bỏ."""
        return [{"type": "function", "function": {"name": t["name"], "description": t.get("description") or "",
                                                  "parameters": DuPhongProvider._schema_gon(t["input_schema"])}}
                for t in tools if isinstance(t, dict) and t.get("input_schema")]

    @staticmethod
    def _khoi(b: Any) -> dict[str, Any]:
        """Khối nội dung Claude (dict, hoặc đối tượng SDK khi vòng bắt đầu ở Claude) → dict."""
        if isinstance(b, dict):
            return b
        if hasattr(b, "model_dump"):
            return b.model_dump()
        return {"type": getattr(b, "type", ""), **{k: getattr(b, k) for k in ("text", "id", "name", "input") if hasattr(b, k)}}

    def _tin_openai(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Hội thoại vòng công cụ (khối Claude) → messages giọng OpenAI: tool_use → tool_calls của assistant, tool_result → vai tool."""
        ra: list[dict[str, Any]] = []
        for m in messages:
            vai, nd = m.get("role"), m.get("content")
            if isinstance(nd, str):
                ra.append({"role": vai, "content": nd})
                continue
            khoi = [self._khoi(b) for b in nd or []]
            if vai == "assistant":
                chu = "".join(str(b.get("text") or "") for b in khoi if b.get("type") == "text")
                goi = []
                for b in khoi:
                    if b.get("type") != "tool_use":
                        continue
                    c: dict[str, Any] = {"id": b["id"], "type": "function",
                                         "function": {"name": b["name"], "arguments": json.dumps(b.get("input") or {}, ensure_ascii=False)}}
                    c["extra_content"] = self._chu_ky.get(b["id"]) or {"google": {"thought_signature": CHU_KY_BO_KIEM}}
                    goi.append(c)
                tin: dict[str, Any] = {"role": "assistant", "content": chu or None}
                if goi:
                    tin["tool_calls"] = goi
                ra.append(tin)
                continue
            chu_them: list[dict[str, Any]] = []
            for b in khoi:
                if b.get("type") == "tool_result":
                    kq = b.get("content")
                    if isinstance(kq, list):
                        kq = "".join(str(self._khoi(x).get("text") or "") for x in kq)
                    ra.append({"role": "tool", "tool_call_id": b.get("tool_use_id"), "content": str(kq or "")})
                elif b.get("type") == "text":
                    chu_them.append({"type": "text", "text": str(b.get("text") or "")})
                elif b.get("type") == "image" and (b.get("source") or {}).get("type") == "base64":
                    src = b["source"]
                    chu_them.append({"type": "image_url", "image_url": {"url": f"data:{src['media_type']};base64,{src['data']}"}})
            if chu_them:
                ra.append({"role": vai, "content": chu_them})
        return ra

    def _luot_cong_cu(self, n: Nguon, model: str, khoa: str, system: str, messages: list[dict[str, Any]],
                      tools: list[dict[str, Any]], max_tokens: int) -> ToolTurn:
        than: dict[str, Any] = {"model": model, "messages": [{"role": "system", "content": bo_ranh_gioi(system)}, *self._tin_openai(messages)],
                                "max_completion_tokens": max(max_tokens, 1500), "temperature": 0.6, "reasoning_effort": "minimal"}   # SRS-536: "low" chậm tới 28 s
        ct = self._cong_cu_openai(tools)
        if ct:
            than["tools"] = ct
        j = self._goi_http(n, khoa, than, self._han(than))
        self._ghi_so(n, model, j)
        tin = (j.get("choices") or [{}])[0].get("message") or {}
        chu = _bo_nghi(str(tin.get("content") or ""))
        goi: list[ToolCall] = []
        khoi: list[dict[str, Any]] = [{"type": "text", "text": chu}] if chu else []
        for c in tin.get("tool_calls") or []:
            f = c.get("function") or {}
            vao = f.get("arguments")
            try:
                vao = json.loads(vao) if isinstance(vao, str) else (vao or {})
            except ValueError:
                raise ValueError(f"{n.ten} trả tham số công cụ không phải JSON") from None
            ma = str(c.get("id") or f"gem_{uuid.uuid4().hex[:12]}")
            if c.get("extra_content"):
                if len(self._chu_ky) > 2000:
                    self._chu_ky.clear()
                self._chu_ky[ma] = c["extra_content"]
            goi.append(ToolCall(id=ma, name=str(f.get("name") or ""), input=vao if isinstance(vao, dict) else {}))
            khoi.append({"type": "tool_use", "id": ma, "name": str(f.get("name") or ""), "input": vao if isinstance(vao, dict) else {}})
        if not chu and not goi:
            raise ValueError(f"{n.ten} trả lời rỗng")
        return ToolTurn(text=chu, tool_calls=goi, assistant_content=khoi, stop_reason="tool_use" if goi else "end_turn")

    @staticmethod
    def _tin(messages: list[Message]) -> list[dict[str, Any]]:
        return [{"role": m.role, "content": m.content} for m in messages]

    # --- bề mặt LLMProvider ---------------------------------------------------------------------

    def chat(self, system: str, messages: list[Message], max_tokens: int = 256) -> str:
        return self._thu("chat", lambda: self._chinh.chat(system, messages, max_tokens),
                         lambda n, m, k: self._chu(n, m, k, system, messages, max_tokens))

    def reply(self, system: str, messages: list[Message], max_tokens: int = 256) -> str:
        return self._thu("reply", lambda: self._chinh.reply(system, messages, max_tokens),
                         lambda n, m, k: self._chu(n, m, k, system, messages, max_tokens))

    def _chu(self, n: Nguon, model: str, khoa: str, system: str, messages: list[Message], max_tokens: int) -> str:
        chu = _bo_nghi(self._hoi(n, model, khoa, system, self._tin(messages), max_tokens))
        if not chu:
            raise ValueError(f"{n.ten} trả lời rỗng")
        return chu

    def extract(self, system: str, messages: list[Message], json_schema: dict[str, Any]) -> dict[str, Any]:
        def phu(n: Nguon, model: str, khoa: str) -> dict[str, Any]:
            v = _json_dau(self._hoi(n, model, khoa, system, self._tin(messages), 4096, json_schema))
            if not isinstance(v, dict):
                raise ValueError(f"{n.ten} trả JSON không phải object")
            return chuan_theo_schema(v, json_schema)
        return self._thu("extract", lambda: self._chinh.extract(system, messages, json_schema), phu)

    def converse(self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
                 max_tokens: int = 1024) -> ToolTurn:
        # Gemini chạy vòng công cụ thật (SRS-5.1zzzzzzz512). Groq trả chữ không gọi công cụ (vòng lặp của engine vẫn dừng đúng); stop_reason
        # "du_phong" cho vòng nào cần biết lời không qua công cụ (agent bán viết lại với đủ khối dữ liệu, SRS-5.1zzzzzzz308).
        msgs = [Message(m["role"], m["content"]) for m in messages if isinstance(m.get("content"), str)]

        def phu(n: Nguon, m: str, k: str) -> ToolTurn:
            if n.ten == "Gemini":
                return self._luot_cong_cu(n, m, k, system, messages, tools, max_tokens)
            return ToolTurn(text=self._chu(n, m, k, system, msgs, max_tokens), tool_calls=[], stop_reason="du_phong")
        return self._thu("converse", lambda: self._chinh.converse(system, messages, tools, max_tokens), phu)

    @staticmethod
    def _co_pdf(items: list[tuple[bytes, str]]) -> bool:
        return any(not str(mime).startswith("image/") for _, mime in items)

    @staticmethod
    def _anh(items: list[tuple[bytes, str]]) -> list[dict[str, Any]]:
        if DuPhongProvider._co_pdf(items):
            raise ValueError("dự phòng chỉ đọc ảnh, không đọc PDF / tệp khác")
        return [{"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(b).decode('ascii')}"}}
                for b, mime in items]

    def describe_media(self, items: list[tuple[bytes, str]], instruction: str, max_tokens: int = 1024) -> str:
        def phu(n: Nguon, model: str, khoa: str) -> str:
            tin = [{"role": "user", "content": [*self._anh(items), {"type": "text", "text": instruction}]}]
            chu = _bo_nghi(self._hoi(n, model, khoa, "Đọc ảnh BĐS khách gửi, trả lời tiếng Việt, chỉ điều nhìn thấy.", tin, max_tokens))
            if not chu:
                raise ValueError(f"{n.ten} đọc ảnh rỗng")
            return chu
        return self._thu("describe_media", lambda: self._chinh.describe_media(items, instruction, max_tokens), phu, can_anh=True,
                         chi_claude=self._co_pdf(items))

    def group_media(self, items: list[tuple[bytes, str]], labels: list[str], instruction: str,
                    json_schema: dict[str, Any]) -> dict[str, Any]:
        def phu(n: Nguon, model: str, khoa: str) -> dict[str, Any]:
            noi = [x for (b, mime), nhan in zip(items, labels) for x in ({"type": "text", "text": f"Tệp: {nhan}"},
                                                                         *self._anh([(b, mime)]))]
            tin = [{"role": "user", "content": [*noi, {"type": "text", "text": instruction}]}]
            v = _json_dau(self._hoi(n, model, khoa, instruction, tin, 4096, json_schema))
            return chuan_theo_schema(v, json_schema) if isinstance(v, dict) else {}
        return self._thu("group_media", lambda: self._chinh.group_media(items, labels, instruction, json_schema), phu, can_anh=True,
                         chi_claude=self._co_pdf(items))

    def _phu_doc_anh(self, items: list[tuple[bytes, str]], instruction: str, json_schema: dict[str, Any]):
        def phu(n: Nguon, model: str, khoa: str) -> dict[str, Any]:
            tin = [{"role": "user", "content": [*self._anh(items), {"type": "text", "text": instruction}]}]
            v = _json_dau(self._hoi(n, model, khoa, instruction, tin, 4096, json_schema))
            return chuan_theo_schema(v, json_schema) if isinstance(v, dict) else {}
        return phu

    def extract_media(self, items: list[tuple[bytes, str]], instruction: str, json_schema: dict[str, Any]) -> dict[str, Any]:
        return self._thu("extract_media", lambda: self._chinh.extract_media(items, instruction, json_schema),
                         self._phu_doc_anh(items, instruction, json_schema), can_anh=True, chi_claude=self._co_pdf(items))

    def extract_media_re(self, items: list[tuple[bytes, str]], instruction: str, json_schema: dict[str, Any]) -> dict[str, Any]:
        """Đọc ảnh RẺ (sticker, SRS-5.1zzzzzzz122): nguồn dự phòng miễn phí nhìn được ảnh (Gemini) TRƯỚC, Claude sau cùng khi tất cả hỏng."""
        phu = self._phu_doc_anh(items, instruction, json_schema)
        for n in self._nguon:
            if not n.nhin_anh:
                continue
            for model in n.models:
                for khoa in n.khoa:
                    try:
                        return phu(n, model, khoa)
                    except Exception as e:  # noqa: BLE001
                        log.warning("đọc ảnh rẻ: %s lỗi (%s) — thử tiếp", n.ten, type(e).__name__)
        return self._chinh.extract_media(items, instruction, json_schema)

    def __getattr__(self, ten: str) -> Any:   # thuộc tính riêng của Claude (vd _so, _chat_model) — chuyển xuống đường chính
        if ten == "_chinh":
            raise AttributeError(ten)
        return getattr(self._chinh, ten)
