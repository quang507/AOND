"""Claude (Anthropic) implementation of the LLM abstraction.

Model đọc từ `Settings` (một nguồn: bot/cau-hinh-loi.env): Sonnet 5.5 viết lời + bóc tách, Haiku 5.5 đọc ảnh / tài liệu.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
from typing import Any

from ..config import Settings
from ..imaging import downscale_image
from ..so_token import SoToken
from .base import KHONG_NGHI_LUOT, MODEL_CHAT_LUOT, TRONG_LUOT_CHAT, LLMProvider, LuotBiTuChoi, Message, ToolCall, ToolTurn, bo_suy_nghi, tach_on_dinh

log = logging.getLogger(__name__)

# SRS-5.1zzzzzzz541 (audit ECC P1-8): hạn chờ theo loại lượt gọi. Client chung 120 s × 1 lần thử lại (cho đọc ảnh / tài liệu dài) làm lượt
# chat treo tới 240 s mới lỗi — quá 90 s bridge đã gửi lại, quá ~150 s khách mất lời. Lượt chữ hạn ngắn, KHÔNG tự thử lại: quá hạn là
# `APITimeoutError` → `du_phong.nen_doi_sang` đổi sang Gemini / Groq ngay trong ngân sách của lượt.
HAN_CLAUDE_GIAY = {"chat": 30.0, "agent": 30.0, "extract": 60.0, "extract_luot": 30.0}   # extract_luot: bóc tách trong lượt chat (SRS-554)


def _doc_mang_chiu_loi(s: str) -> list[Any]:
    """Đọc mảng JSON mà Haiku đóng ngoặc lệch: thừa `}` trước `]` (log khung bắn thử: `…}}}]`, lỗi ở 2 ký tự cuối, gọi lại ra y
    hệt). Đọc lần lượt từng phần tử, bỏ qua dấu `}` / `,` / khoảng trắng lạc giữa các phần tử; hỏng chỗ khác thì ném ValueError."""
    dec = json.JSONDecoder(strict=False)
    i = s.index("[") + 1
    ra: list[Any] = []
    while True:
        while i < len(s) and s[i] in " \t\r\n,}":
            i += 1
        if i >= len(s) or s[i] == "]":
            return ra
        x, i = dec.raw_decode(s, i)
        ra.append(x)


def chuan_theo_schema(v: Any, schema: dict[str, Any]) -> Any:
    """Đưa đầu ra công cụ về đúng dạng schema đã khai. 19/10/2026 (SRS-5.1zzzzzzz78): Haiku có lượt trả cả danh sách `operations`
    thành MỘT CHUỖI JSON (log bắn thử: 300 phần tử 'str') — code lọc `isinstance(op, dict)` bỏ sạch, mọi ô của lượt đó mất ("diện
    tích sàn tầm 170m vuông" không được ghi). Ô schema là object / array mà model trả chuỗi JSON thì giải; giải không được thì để
    nguyên cho chỗ dùng tự lọc. Chỉ đọc theo schema, không đoán nội dung."""
    t = (schema or {}).get("type")
    if t in ("object", "array") and isinstance(v, str):
        # Bắn thử sau bản đầu: chuỗi vẫn còn — không phải JSON chặt (ký tự xuống dòng trần trong chuỗi, chữ thừa sau dấu đóng).
        # Nhận ký tự điều khiển (strict=False) và đọc giá trị JSON đầu tiên từ dấu mở ngoặc, bỏ đuôi thừa.
        mo = min((i for i in (v.find("["), v.find("{")) if i >= 0), default=-1)
        try:
            try:
                v = json.JSONDecoder(strict=False).raw_decode(v[mo:] if mo >= 0 else v)[0]
            except ValueError:
                if t != "array":
                    raise
                v = _doc_mang_chiu_loi(v)
        except ValueError as e:
            # Khung của chuỗi (chữ / số → x, gộp lặp) + vị trí lỗi: thấy hỏng kiểu gì mà không lộ dữ liệu khách.
            khung = re.sub(r"x+", "x", re.sub(r"[^\[\]{}\":,'\\\n]", "x", v))[:240]
            log.warning("Đầu ra công cụ: ô %s là chuỗi không giải được (%s tại %s, dài %d) khung=%r", t, type(e).__name__,
                        getattr(e, "pos", "?"), len(v), khung)
            return v
    if t == "object" and isinstance(v, dict):
        props = schema.get("properties") or {}
        them = schema.get("additionalProperties")
        return {k: chuan_theo_schema(x, props.get(k) or (them if isinstance(them, dict) else {})) for k, x in v.items()}
    if t == "array" and isinstance(v, list):
        return [chuan_theo_schema(x, schema.get("items") or {}) for x in v]
    return v


def muc_no_luc() -> str:
    """SRS-5.1zzzzzzz482 (chủ dự án 13/11/2026: "rep càng nhanh càng tốt"): env `AIOI_EFFORT` = low | medium | high → gửi
    `output_config.effort` cho mọi lượt gọi chữ (model chat / bóc tách). Sonnet 5.5 mặc định `high`; tài liệu Anthropic khuyên lượt chat
    bắt đầu ở `low`. Trống / giá trị khác = không gửi (như trước). Một nguồn ở `bot/cau-hinh-loi.env`."""
    v = os.environ.get("AIOI_EFFORT", "").strip().lower()
    return v if v in ("low", "medium", "high") else ""


class ClaudeProvider(LLMProvider):
    def __init__(self, settings: Settings):
        import anthropic  # imported lazily so offline/mock runs need no SDK

        # Bounded timeout + one retry so a blocked/slow network fails fast in dev instead of
        # hanging on the SSL read (default SDK timeout is 10 minutes). 120s gives long vision
        # jobs (full multi-page document transcription, up to several thousand tokens) room.
        self._client = anthropic.Anthropic(
            api_key=settings.anthropic_api_key,
            timeout=120.0,
            max_retries=1,
        )
        # Bản sao chung kết nối, khác hạn chờ (SRS-5.1zzzzzzz541) — `_tao` chọn theo nhãn lượt gọi.
        self._client_theo_viec = {nhan: self._client.with_options(timeout=han, max_retries=0)
                                  for nhan, han in HAN_CLAUDE_GIAY.items()}
        self._chat_model = settings.chat_model
        self._extract_model = settings.extract_model  # cheap model for structured extraction/ops
        self._vision_model = settings.vision_model
        # Mỗi lượt gọi ghi token + model thật vào sổ Supabase (cong_token) để /admin quy ra đô (SRS-5.1zzzzzzz49).
        self._so = SoToken.tu_cau_hinh(settings.supabase_url, settings.supabase_service_role_key)
        # SRS-5.1zzzzzzz244: model API từ chối tool_choice ép một công cụ ("tool_choice: type tool and any are not supported" — bắn thử
        # Sonnet 5.5 28/10, mọi lượt chat 400) → nhớ model đó, các lượt sau gửi tool_choice auto.
        self._khong_ep_tool: set[str] = set()
        self._khong_effort: set[str] = set()   # model API từ chối `output_config.effort` → nhớ, các lượt sau không gửi (SRS-5.1zzzzzzz482)
        self._khong_tat_nghi: set[str] = set()   # model API từ chối `thinking: between_tools` → nhớ, các lượt sau không gửi (SRS-5.1zzzzzzz483)

    def _tao(self, nhan: str, **kw: Any) -> Any:
        """messages.create + báo sổ lỗi khi API từ chối (hết số dư, quá tải…) rồi ném lên như cũ (SRS-5.1zzzzzzz56).
        Model không nhận tool_choice ép công cụ (SRS-5.1zzzzzzz244) → gửi lại một lần với tool_choice auto, nhớ model cho các lượt sau."""
        ep = isinstance(kw.get("tool_choice"), dict) and kw["tool_choice"].get("type") in ("tool", "any")
        if ep and kw.get("model") in self._khong_ep_tool:
            kw = {**kw, "tool_choice": {"type": "auto"}}
            ep = False
        # `extra_body` thay cho tham số `output_config`: SDK cũ trên máy chạy (pyproject cho phép anthropic>=0.49) chưa có tham số đó.
        muc = muc_no_luc()
        co_effort = bool(muc and "extra_body" not in kw and str(kw.get("model") or "").startswith("claude-")
                         and kw.get("model") != self._vision_model and kw.get("model") not in self._khong_effort)
        if co_effort:
            kw = {**kw, "extra_body": {"output_config": {"effort": muc}}}
        # SRS-5.1zzzzzzz483: bước viết lời người bán (`KHONG_NGHI_LUOT`) → `between_tools` = không nghĩ trước khi viết. Chỉ Sonnet 5.5 nhận giá trị
        # này (model khác 400); đi cùng effort tối đa `high` — `muc_no_luc` chỉ cho low / medium / high.
        tat_nghi = bool(KHONG_NGHI_LUOT.get() and "thinking" not in kw and str(kw.get("model") or "").startswith("claude-sonnet-5-5")
                        and kw.get("model") not in self._khong_tat_nghi)
        if tat_nghi:
            kw = {**kw, "thinking": {"type": "between_tools"}}
        try:
            viec = "extract_luot" if nhan == "extract" and TRONG_LUOT_CHAT.get() else nhan
            resp = self._client_theo_viec.get(viec, self._client).messages.create(**kw)
        except Exception as e:
            if "signature" in str(e) and "thinking" in str(e) and (gon := bo_suy_nghi(kw["messages"])) != kw["messages"]:
                # SRS-5.1zzzzzzz564: khối suy nghĩ không khớp lời nhắc đang gửi → bỏ khối rồi gửi lại một lần (400 không nằm trong `nen_doi_sang`, lượt sẽ mất lời)
                log.warning("Khối suy nghĩ không khớp lời nhắc — gửi lại không kèm")
                return self._tao(nhan, **{**kw, "messages": gon})
            if tat_nghi and "thinking" in str(e):
                self._khong_tat_nghi.add(str(kw.get("model")))
                log.warning("Model %s không nhận thinking between_tools — gửi lại không kèm", kw.get("model"))
                return self._tao(nhan, **{k: v for k, v in kw.items() if k != "thinking"})
            if co_effort and ("effort" in str(e) or "output_config" in str(e)):
                self._khong_effort.add(str(kw.get("model")))
                log.warning("Model %s không nhận output_config.effort — gửi lại không kèm", kw.get("model"))
                return self._tao(nhan, **{k: v for k, v in kw.items() if k != "extra_body"})
            if ep and "tool_choice" in str(e) and "not supported" in str(e):
                self._khong_ep_tool.add(str(kw.get("model")))
                log.warning("Model %s không nhận tool_choice ép công cụ — chuyển sang auto", kw.get("model"))
                return self._tao(nhan, **kw)
            self._so.bao_loi(nhan, e)
            raise
        if getattr(resp, "stop_reason", None) == "refusal":
            # SRS-5.1zzzzzzz563: từ chối là HTTP 200, nội dung rỗng — bản trước đi tiếp như lượt thường: ô khách nói mất im lặng.
            self._so.ghi(nhan, str(kw.get("model")), resp)
            e = LuotBiTuChoi(f"model từ chối lượt này (loại: {getattr(getattr(resp, 'stop_details', None), 'category', None) or '?'})")
            self._so.bao_loi(nhan, e)
            raise e
        return resp

    @staticmethod
    def _sys(system: str) -> list[dict[str, Any]]:
        """Wrap the system prompt as cacheable block(s). The system (persona + the big project
        MEMORY block) is re-sent on every extract call and every agent-loop step; prompt caching
        makes those repeats ~10% of the input cost, with NO change to the output. Ephemeral cache
        lives ~5 min — long enough for a loop turn and back-to-back messages in one conversation.

        SRS-5.1zzzzzzz166: chỗ dựng prompt đặt `RANH_GIOI_CACHE` sau đoạn chữ cố định thì cắt hai khối — điểm cache thứ nhất ở cuối
        khối ổn định (lượt sau, khách khác dùng lại được dù đuôi đổi), điểm thứ hai ở cuối cả chuỗi (gọi lại trong CÙNG lượt vẫn trúng
        như trước). Không có dấu thì một khối như cũ. Khối rỗng bị API từ chối nên bỏ."""
        on_dinh, dong = tach_on_dinh(system)
        # SRS-5.1zzzzzzz213 (26/10, nhật ký 5 khách: mỗi lượt chat cache_w 600–4.000 token cho ĐUÔI đổi mỗi lượt, chưa kể lượt gọi lại
        # nối thêm "=== VIẾT LẠI ===" nên đuôi không bao giờ được đọc lại): đuôi KHÔNG đặt điểm cache — ghi cache đắt 1,25 lần token
        # thường, đọc lại mới rẻ; thứ không ai đọc lại thì đừng ghi. Chỉ khối ổn định trước dấu có điểm cache. Không có dấu → một khối
        # có cache như cũ (lượt lập thao tác / prompt chưa đặt dấu).
        if not dong.strip():
            return [{"type": "text", "text": on_dinh if on_dinh.strip() else (system or " "), "cache_control": {"type": "ephemeral"}}]
        khoi: list[dict[str, Any]] = []
        if on_dinh.strip():
            khoi.append({"type": "text", "text": on_dinh, "cache_control": {"type": "ephemeral"}})
        khoi.append({"type": "text", "text": dong})
        return khoi

    def chat(self, system: str, messages: list[Message], max_tokens: int = 256) -> str:
        resp = self._tao("chat",
            model=MODEL_CHAT_LUOT.get() or self._chat_model,
            max_tokens=max_tokens,
            system=self._sys(system),
            messages=[{"role": m.role, "content": m.content} for m in messages],
        )
        self._so.ghi("chat", MODEL_CHAT_LUOT.get() or self._chat_model, resp)
        return "".join(b.text for b in resp.content if b.type == "text").strip()

    def reply(self, system: str, messages: list[Message], max_tokens: int = 256) -> str:
        # Lời trả khách là chữ thường (SRS-5.1zzzzzzz246). Công cụ hai ô `gui_khach` (SRS-5.1zzzzzzz76) và công tắc
        # `AIOI_CONG_CU_GUI_KHACH` đã gỡ 14/11/2026 (SRS-5.1zzzzzzz490) — công tắc nằm ở "tat" từ 28/10, mô tả công cụ còn dặn mở bằng lời khen.
        # Lời rỗng thì gọi lại một lần và ghi sổ lỗi (chỉ lý do, không nội dung).
        for lan in range(2):
            resp = self._tao("chat",
                model=MODEL_CHAT_LUOT.get() or self._chat_model,
                max_tokens=max_tokens + 300,
                system=self._sys(system),
                messages=[{"role": m.role, "content": m.content} for m in messages],
            )
            self._so.ghi("chat", MODEL_CHAT_LUOT.get() or self._chat_model, resp)
            loi = "".join(b.text for b in resp.content if b.type == "text").strip()
            if loi:
                return loi
            self._so.ghi_loi("claude chat", f"lời gửi khách rỗng (lần {lan + 1}): stop={getattr(resp, 'stop_reason', '?')}")
        return ""

    def extract(
        self, system: str, messages: list[Message], json_schema: dict[str, Any]
    ) -> dict[str, Any]:
        # Tool-based extraction: force a single tool call whose input IS the
        # structured result. More robust and faster than output_config here.
        # 19/10/2026 (SRS-5.1zzzzzzz76): trần 1024 → 4096. Lượt lập thao tác kê lại MỌI ô kèm cụm trích bằng chứng (SRS-5.1zzzzzzz73)
        # trên cả hội thoại; bắn thử: tới lượt 9 ô vừa nói ("diện tích sàn tầm 170m vuông") không vào kế hoạch, không dòng "Bỏ ô" nào.
        resp = self._tao("extract",
            model=self._extract_model,
            max_tokens=4096,
            system=self._sys(system),
            messages=[{"role": m.role, "content": m.content} for m in messages],
            tools=[
                {
                    "name": "save_property_data",
                    "description": "Lưu các trường thông tin BĐS trích xuất được từ hội thoại.",
                    "input_schema": json_schema,
                }
            ],
            tool_choice={"type": "tool", "name": "save_property_data"},
        )
        self._so.ghi("extract", self._extract_model, resp)
        if getattr(resp, "stop_reason", None) == "max_tokens":
            self._so.ghi_loi("claude extract", "kết quả bóc tách bị cắt vì chạm trần token — ô cuối có thể mất")
        for block in resp.content:
            if block.type == "tool_use":
                return chuan_theo_schema(dict(block.input), json_schema)
        return {}

    def converse(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
        max_tokens: int = 1024,
    ) -> ToolTurn:
        # One turn of native tool use. The engine appends the returned assistant_content and the
        # tool_results, then calls again — a manual agentic loop (fine-grained control so the
        # engine gates/verifies every tool). tools are plain Claude tool defs.
        resp = self._tao("agent",
            model=MODEL_CHAT_LUOT.get() or self._chat_model,
            max_tokens=max_tokens,
            system=self._sys(system),
            messages=messages,
            tools=tools,
        )
        self._so.ghi("agent", MODEL_CHAT_LUOT.get() or self._chat_model, resp)
        text = "".join(b.text for b in resp.content if b.type == "text").strip()
        calls = [ToolCall(id=b.id, name=b.name, input=dict(b.input))
                 for b in resp.content if b.type == "tool_use"]  # CUSTOM tools only (server tools
        # like web_search run server-side and land in resp.content already — nothing to execute).
        return ToolTurn(text=text, tool_calls=calls, assistant_content=resp.content,
                        stop_reason=resp.stop_reason or "end_turn")

    def describe_media(self, items: list[tuple[bytes, str]], instruction: str,
                       max_tokens: int = 1024) -> str:
        # Vision/OCR read (`AIOI_VISION_MODEL`). Images are downscaled first (the API
        # has its own per-image size limits); a PDF goes as a document block. Multiple
        # files are read in ONE call so a batch costs a single request. `max_tokens` is
        # raised for full-document transcription (a multi-page phân lô needs headroom).
        content: list[dict[str, Any]] = []
        for data, media_type in items:
            if media_type == "application/pdf":
                b64 = base64.standard_b64encode(data).decode("ascii")
                content.append({
                    "type": "document",
                    "source": {"type": "base64", "media_type": media_type, "data": b64},
                })
            else:
                small, small_type = downscale_image(data, media_type)
                b64 = base64.standard_b64encode(small).decode("ascii")
                content.append({
                    "type": "image",
                    "source": {"type": "base64", "media_type": small_type, "data": b64},
                })
        content.append({"type": "text", "text": instruction})
        resp = self._tao("vision",
            model=self._vision_model,
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": content}],
        )
        self._so.ghi("vision", self._vision_model, resp)
        return "".join(b.text for b in resp.content if b.type == "text").strip()

    def group_media(
        self,
        items: list[tuple[bytes, str]],
        labels: list[str],
        instruction: str,
        json_schema: dict[str, Any],
    ) -> dict[str, Any]:
        # A text label right before each image/doc lets the model refer back to it by
        # filename in its grouping — the API has no other way to tag an image block.
        content: list[dict[str, Any]] = []
        for (data, media_type), label in zip(items, labels):
            content.append({"type": "text", "text": f"--- Tệp: {label} ---"})
            if media_type == "application/pdf":
                b64 = base64.standard_b64encode(data).decode("ascii")
                content.append({
                    "type": "document",
                    "source": {"type": "base64", "media_type": media_type, "data": b64},
                })
            else:
                small, small_type = downscale_image(data, media_type)
                b64 = base64.standard_b64encode(small).decode("ascii")
                content.append({
                    "type": "image",
                    "source": {"type": "base64", "media_type": small_type, "data": b64},
                })
        content.append({"type": "text", "text": instruction})
        resp = self._tao("group",
            model=self._vision_model,
            max_tokens=1536,
            messages=[{"role": "user", "content": content}],
            tools=[
                {
                    "name": "nhom_tep_theo_can",
                    "description": "Nhóm các tệp ảnh/tài liệu theo từng căn hoặc theo thông tin chung dự án.",
                    "input_schema": json_schema,
                }
            ],
            tool_choice={"type": "tool", "name": "nhom_tep_theo_can"},
        )
        self._so.ghi("group", self._vision_model, resp)
        for block in resp.content:
            if block.type == "tool_use":
                return chuan_theo_schema(dict(block.input), json_schema)
        return {"nhom": []}

    def extract_media(
        self, items: list[tuple[bytes, str]], instruction: str, json_schema: dict[str, Any]
    ) -> dict[str, Any]:
        content: list[dict[str, Any]] = []
        for data, media_type in items:
            if media_type == "application/pdf":
                b64 = base64.standard_b64encode(data).decode("ascii")
                content.append({
                    "type": "document",
                    "source": {"type": "base64", "media_type": media_type, "data": b64},
                })
            else:
                small, small_type = downscale_image(data, media_type)
                b64 = base64.standard_b64encode(small).decode("ascii")
                content.append({
                    "type": "image",
                    "source": {"type": "base64", "media_type": small_type, "data": b64},
                })
        content.append({"type": "text", "text": instruction})
        resp = self._tao("read-doc",
            model=self._vision_model,
            max_tokens=4096,  # a price list can have many rows
            messages=[{"role": "user", "content": content}],
            tools=[{"name": "luu_du_lieu", "description": "Lưu dữ liệu trích xuất từ tài liệu.",
                    "input_schema": json_schema}],
            tool_choice={"type": "tool", "name": "luu_du_lieu"},
        )
        self._so.ghi("read-doc", self._vision_model, resp)
        for block in resp.content:
            if block.type == "tool_use":
                return chuan_theo_schema(dict(block.input), json_schema)
        return {}
