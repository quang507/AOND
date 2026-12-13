"""Provider-agnostic interface. The engine only ever talks to this."""
from __future__ import annotations

import contextvars
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any


# Ranh giới "phần ỔN ĐỊNH | phần ĐỔI MỖI LƯỢT" trong chuỗi system (SRS-5.1zzzzzzz166, prompt caching). Chỗ dựng prompt đặt dấu này ngay
# SAU đoạn chữ cố định; bản Claude cắt tại đó thành hai khối và đặt điểm cache ở cuối khối ổn định, các bản khác (Gemini / Groq / mock)
# bỏ dấu đi — chữ đưa cho model sau khi bỏ dấu giống HỆT chữ lúc chưa có dấu.
RANH_GIOI_CACHE = "<<RANH_GIOI_CACHE>>"


def tach_on_dinh(system: str) -> tuple[str, str]:
    """(phần ổn định, phần còn lại) cắt ở dấu đầu tiên; không có dấu thì (system, "")."""
    truoc, dau, sau = system.partition(RANH_GIOI_CACHE)
    if not dau:
        return system, ""
    return truoc, sau.replace(RANH_GIOI_CACHE, "")


def bo_ranh_gioi(system: str) -> str:
    return system.replace(RANH_GIOI_CACHE, "")


# SRS-5.1zzzzzzz234 (chủ dự án 28/10/2026: "thử Sonnet cho tài khoản thử đi"; ảnh bot anh Luận chat bằng sonnet-4-6): model CHAT của MỘT lượt
# đè model mặc định. Engine đặt cho ID thử (`la_id_thu`) rồi trả lại sau lượt; khách thật vẫn `AIOI_CHAT_MODEL` (hiện Sonnet 5.5, cùng model với ID thử). Bóc tách / đọc ảnh
# không đổi. Đặt env `AIOI_CHAT_MODEL_THU=tat` để tắt.
MODEL_CHAT_LUOT: contextvars.ContextVar[str | None] = contextvars.ContextVar("model_chat_luot", default=None)


# SRS-5.1zzzzzzz239 (chủ dự án 28/10/2026: "nếu bắn product đổi sang key gemini bắn từ từ"): `AIOI_CHAT_MODEL_THU=gemini` → MỌI lượt gọi model
# của ID thử (bóc tách, trả lời, đọc ảnh) đi THẲNG Gemini qua `DuPhongProvider`, không chạm Claude; Gemini hỏng thì lượt đó hỏng (không rơi về
# Claude — bắn thử không được tốn tiền Claude). Khách thật không đổi.
NGUON_LUOT: contextvars.ContextVar[str | None] = contextvars.ContextVar("nguon_luot", default=None)

# SRS-5.1zzzzzzz483 (chủ dự án 13/11/2026: "tăng tốc lượt bản tin"): bước VIẾT lời người bán (agent_gop.viet) không nghĩ thêm — bước đọc / ghi
# đã nghĩ và áp xong; đo 13/11 bước viết bản tin ra 1.249 token cho lời 673 token (gần nửa là nghĩ). Provider Claude đọc cờ này.
KHONG_NGHI_LUOT: contextvars.ContextVar[bool] = contextvars.ContextVar("khong_nghi_luot", default=False)
# SRS-5.1zzzzzzz554 (audit 25/11 P1-18): đang trong lượt chat chữ (`Engine.handle`) — bóc tách Claude hạn 30 s như lượt chat (ngoài lượt 60 s).
TRONG_LUOT_CHAT: contextvars.ContextVar[bool] = contextvars.ContextVar("trong_luot_chat", default=False)
CHI_GEMINI = "gemini"


def model_chat_thu() -> str | None:
    """Model chat RIÊNG cho ID thử: env `AIOI_CHAT_MODEL_THU`; "tat" / rỗng → None (ID thử chat cùng model khách thật). Mặc định "tat" từ
    SRS-5.1zzzzzzz235 (khách thật đã chuyển Sonnet 5.5 — bắn thử phải đo đúng model khách gặp); muốn so model khác thì đặt env này."""
    v = os.getenv("AIOI_CHAT_MODEL_THU", "tat").strip()
    return None if v.lower() in ("", "tat", "off") else v

@dataclass
class Message:
    role: str  # "user" | "assistant"
    content: str


@dataclass
class ToolCall:
    """One tool the model asked to run this turn."""
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class ToolTurn:
    """One turn of a tool-using agent loop: the model's text so far, any tools it wants run,
    and an opaque `assistant_content` payload to echo back to continue the loop (provider-
    specific — Claude's raw content blocks). No tool_calls ⇒ the model is done (end_turn).
    `stop_reason` = "pause_turn" means a SERVER tool (e.g. web_search) needs another round-trip
    to continue — the engine re-sends without adding tool_results."""
    text: str
    tool_calls: list["ToolCall"]
    assistant_content: Any = None
    stop_reason: str = "end_turn"


class LuotBiTuChoi(Exception):
    """Model từ chối lượt này (HTTP 200, `stop_reason: refusal`): `content` rỗng hoặc dở dang, không dùng được — đổi sang model dự phòng (SRS-563)."""


class LLMProvider(ABC):
    """Minimal surface the conversation engine needs.

    Two capabilities:
      - `chat`: produce a short natural-language reply given a system prompt + history.
      - `extract`: return structured JSON matching `json_schema` from the conversation.

    Three capabilities: `chat`, `extract`, and `describe_media` (vision/OCR — read a
    photo or PDF the seller sent and say, honestly, what's in it).

    Keeping this tiny is the whole point of the abstraction — any backend (Claude,
    Gemini, or a local Blackwell model later) implements these methods.
    """

    @abstractmethod
    def chat(self, system: str, messages: list[Message], max_tokens: int = 256) -> str:
        ...

    def reply(self, system: str, messages: list[Message], max_tokens: int = 256) -> str:
        """Lời GỬI KHÁCH (khác `chat` — văn bản nội bộ như tóm tắt trang web). Mặc định = `chat`; bản Claude tách ghi chú tự soát
        của model ra khỏi lời gửi khách (SRS-5.1zzzzzzz76)."""
        return self.chat(system, messages, max_tokens=max_tokens)

    @abstractmethod
    def extract(
        self, system: str, messages: list[Message], json_schema: dict[str, Any]
    ) -> dict[str, Any]:
        ...

    @abstractmethod
    def describe_media(self, items: list[tuple[bytes, str]], instruction: str,
                       max_tokens: int = 1024) -> str:
        """Read one or more images/PDFs — each a (raw bytes, MIME type) pair — in a
        single call, and return a Vietnamese description following `instruction`.
        Used for seller-sent photos / sổ hồng; `max_tokens` is raised for full transcription."""
        ...

    @abstractmethod
    def group_media(
        self,
        items: list[tuple[bytes, str]],
        labels: list[str],
        instruction: str,
        json_schema: dict[str, Any],
    ) -> dict[str, Any]:
        """Vision + structured extraction in ONE call: read a BATCH of images/PDFs (each
        paired with a `label` — its filename, so the model can refer to files by name) and
        return JSON matching `json_schema` — used to group a multi-file batch (a folder,
        several links) by which listing/project each file actually belongs to."""
        ...

    @abstractmethod
    def extract_media(
        self, items: list[tuple[bytes, str]], instruction: str, json_schema: dict[str, Any]
    ) -> dict[str, Any]:
        """Vision + structured extraction: read image(s)/PDF(s) and return JSON matching
        `json_schema`. General-purpose (no per-file labels) — used e.g. to pull a whole
        PRICE-LIST / inventory table (many units × price) out of a brochure PDF."""
        ...

    def converse(
        self, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]],
        max_tokens: int = 1024,
    ) -> ToolTurn:
        """ONE turn of a tool-using agent loop (native function calling). `messages` is in the
        provider's chat format; `tools` are tool definitions. Returns a ToolTurn. The engine
        runs the loop (executes tools, echoes results) so IT keeps control of guardrails.
        Default: providers without tool support degrade to a plain text reply (no tool calls),
        so the agent loop still terminates — real tool use is overridden in ClaudeProvider."""
        msgs = [Message(m["role"], m["content"]) for m in messages if isinstance(m.get("content"), str)]
        return ToolTurn(text=self.chat(system, msgs, max_tokens), tool_calls=[])


def bo_suy_nghi(tin: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Bản sao hội thoại không còn khối suy nghĩ (SRS-5.1zzzzzzz564). Claude 5.5 buộc khối suy nghĩ vào đúng system + công cụ đã sinh ra nó; gửi lại
    sang lời nhắc khác thì API có thể trả 400. Bỏ TRỌN mọi khối (bỏ lẻ ở giữa cũng hỏng); chữ và lần gọi công cụ giữ nguyên."""
    ra: list[dict[str, Any]] = []
    for m in tin:
        nd = m.get("content")
        if m.get("role") == "assistant" and isinstance(nd, list):
            nd = [b for b in nd if (b.get("type") if isinstance(b, dict) else getattr(b, "type", "")) not in ("thinking", "redacted_thinking")]
            if not nd:
                continue
            m = {**m, "content": nd}
        ra.append(m)
    return ra
