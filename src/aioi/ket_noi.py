"""Kết nối HTTP dùng lại cho các lượt gọi Supabase / Gemini nhúng của lõi (SRS-5.1zzzzzzz563).

`urllib.request.urlopen` bắt tay TLS lại ở MỖI lượt gọi: đo trên máy 146 ngày 13/12/2026, một lượt đọc nhỏ mất trung vị ~440 ms (có lượt 1,9 s);
giữ kết nối thì ~130 ms. `mo()` nhận đúng `urllib.request.Request`, trả thứ dùng được như phản hồi của `urlopen` (`with … as r: r.read()`), và
ném đúng các lỗi cũ (`HTTPError` có `.code` / `.read()`, `TimeoutError`, `URLError`) — nơi gọi không phải đổi cách bắt lỗi.
"""
from __future__ import annotations

import io
import ssl
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

import httpx

# Kết nối rảnh quá hạn này thì bỏ, mở mới: ngắn hơn hạn rảnh của phía máy chủ để lượt ghi không rơi vào kết nối đã chết.
GIU_RANH_GIAY = 60.0

_khoa = threading.Lock()
_client: httpx.Client | None = None
_LUOT = threading.local()   # số lượt gọi + ms của luồng đang chạy lượt chat, cho dòng log "thời gian lượt"
_song_song = ThreadPoolExecutor(max_workers=6, thread_name_prefix="doc-kho")


def _lay() -> httpx.Client:
    global _client
    with _khoa:
        if _client is None:
            _client = httpx.Client(verify=ssl.create_default_context(),   # kho chứng chỉ của máy, như urllib
                                   limits=httpx.Limits(max_connections=20, max_keepalive_connections=10, keepalive_expiry=GIU_RANH_GIAY))
        return _client


class _PhanHoi:
    def __init__(self, r: httpx.Response):
        self.status, self.headers, self._than = r.status_code, r.headers, r.content

    def read(self) -> bytes:
        return self._than

    def __enter__(self) -> "_PhanHoi":
        return self

    def __exit__(self, *_: Any) -> None:
        return None


def dem_lai() -> None:
    _LUOT.lan, _LUOT.ms = 0, 0.0


def da_dem() -> dict[str, int]:
    """Lượt gọi mạng trên luồng này từ `dem_lai()` — `cung_luc` chạy ở luồng khác nên không tính vào đây."""
    return {"mang_lan": getattr(_LUOT, "lan", 0), "mang_ms": int(getattr(_LUOT, "ms", 0.0))}


def mo(req: urllib.request.Request, timeout: float) -> _PhanHoi:
    """Thay `urllib.request.urlopen(req, timeout=…)`. Lượt GET gặp kết nối vừa bị máy chủ đóng thì mở lại một lần; lượt ghi KHÔNG tự gửi lại
    (có thể đã tới nơi — gửi lại là ghi đôi)."""
    cach = req.get_method()
    t = time.perf_counter()
    try:
        r = _goi(req, cach, timeout)
    finally:
        _LUOT.lan = getattr(_LUOT, "lan", 0) + 1
        _LUOT.ms = getattr(_LUOT, "ms", 0.0) + (time.perf_counter() - t) * 1000
    if r.status_code >= 300:
        raise urllib.error.HTTPError(req.full_url, r.status_code, r.reason_phrase, r.headers, io.BytesIO(r.content))  # type: ignore[arg-type]
    return _PhanHoi(r)


def _goi(req: urllib.request.Request, cach: str, timeout: float) -> httpx.Response:
    for lan in range(2):
        try:
            return _lay().request(cach, req.full_url, content=req.data, headers=dict(req.header_items()), timeout=timeout)
        except (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError) as e:
            if cach != "GET" or lan:
                raise urllib.error.URLError(e) from e
        except httpx.ReadTimeout as e:
            raise TimeoutError("timed out") from e
        except httpx.TimeoutException as e:
            raise urllib.error.URLError(TimeoutError("timed out")) from e
        except httpx.HTTPError as e:
            raise urllib.error.URLError(e) from e
    raise urllib.error.URLError("mất kết nối")


def cung_luc(*viec: Callable[[], Any]) -> list[Any]:
    """Chạy các lượt ĐỌC độc lập cùng lúc, trả kết quả theo thứ tự; lượt nào lỗi thì ném lỗi đó. Không gọi lồng nhau (hết chỗ trong nhóm luồng)."""
    cho = [_song_song.submit(v) for v in viec]
    return [c.result() for c in cho]
