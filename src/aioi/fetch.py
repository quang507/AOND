"""Fetch a PDF / photo from an external URL, with guardrails (seller-provided links).

Used ONLY on the seller side (T•ai): the seller pastes a link, we fetch it so the
vision model can read it and we can confirm with the owner. NEVER used to answer
buyers — their side stays strictly DB-grounded.

The URL is user-supplied, so fetching it server-side is risky. Guardrails:
  - http/https only
  - SSRF: reject hosts that resolve to private/loopback/link-local/reserved IPs
  - redirects ARE followed, but every hop is re-validated for SSRF
  - hard size cap (read-with-limit) and a timeout
  - content-type allowlist (images + PDF)

Convenience: Google Drive share links (a viewer page) are normalized to the direct
download endpoint first. Google Photos has no such direct path — those stay attach-only.
"""
from __future__ import annotations

import contextvars
import http.client
import io
import ipaddress
import re
import socket
import time
import urllib.request
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlparse

IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
PDF_TYPE = "application/pdf"
ALLOWED_TYPES = IMAGE_TYPES | {PDF_TYPE}


def sniff_media_type(data: bytes) -> str | None:
    """Guess an image/PDF MIME from the leading MAGIC bytes — needed because Google Drive
    (and some CDNs) serve a real PDF/JPEG as 'application/octet-stream', which the declared
    content-type allowlist would wrongly reject. Returns None if the bytes aren't a known
    image/PDF (e.g. an HTML login page)."""
    if data[:5] == b"%PDF-":
        return PDF_TYPE
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None

DEFAULT_MAX_BYTES = 20 * 1024 * 1024  # 20 MB — per-file cap (never read a file partially)
DEFAULT_TIMEOUT = 20.0
# SRS-5.1zzzzzzz544 (audit ECC chat Zalo P1-4): `timeout` của urllib chỉ áp cho MỖI lần đọc socket — máy chủ nhả 1 byte mỗi vài giây giữ luồng
# mãi (`resp.read(n)` không có hạn tổng), mà lượt chat giữ khoá khách + một trong 40 luồng của lõi. Nay đọc theo khối, quá hạn tổng thì bỏ.
HAN_TONG_GIAY = 30.0
_KHOI_DOC = 64 * 1024
# SRS-5.1zzzzzzz545 (rà lại 544): hạn tổng cố định 30 s làm hỏng tệp lớn hợp lệ (PDF 20 MB, tin thoại 25 MB) trên mạng chậm hơn ~0,7 MB/s — hạn tổng
# nay tăng theo trần byte của lần tải, tính với tốc độ tối thiểu chấp nhận được.
TOC_DO_TOI_THIEU = 512 * 1024   # byte / giây


def _han_tong(timeout: float, max_bytes: int) -> float:
    return max(timeout, HAN_TONG_GIAY, max_bytes / TOC_DO_TOI_THIEU)


class FetchError(Exception):
    """Link could not be fetched safely (blocked, too big, unsupported, unreachable)."""


def is_drive_folder(url: str) -> bool:
    """A Google Drive FOLDER link (not a file) — can't be fetched without the Drive API."""
    p = urlparse(url)
    return (p.hostname or "").lower() == "drive.google.com" and "/folders/" in p.path


@dataclass
class FetchedMedia:
    data: bytes
    media_type: str  # one of ALLOWED_TYPES
    filename: str = ""  # from Content-Disposition or the URL — shown back to the seller

    @property
    def kind(self) -> str:
        return "pdf" if self.media_type == PDF_TYPE else "image"

    @property
    def display_name(self) -> str:
        return self.filename or ("tài liệu" if self.kind == "pdf" else "ảnh")


def _url_basename(url: str) -> str:
    name = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
    return name if "." in name else ""  # only use it if it looks like a real filename


def _looks_broken(name: str) -> bool:
    """A filename we couldn't decode cleanly. Real names don't contain control chars,
    the replacement char, or box-drawing/symbol glyphs — those signal mojibake (e.g.
    Google Drive double-encodes non-Latin names into valid-but-garbage UTF-8)."""
    for c in name:
        o = ord(c)
        if o < 0x20 or 0x7F <= o <= 0x9F:      # C0/C1 control chars, DEL
            return True
        if o == 0xFFFD or 0x2500 <= o <= 0x25FF:  # replacement char, box-drawing/blocks
            return True
    return False


def _filename_from_headers(headers) -> str:
    """Parse a Content-Disposition filename, handling UTF-8 (Vietnamese names) correctly.

    Prefer the RFC 5987 `filename*=UTF-8''...` form. For a plain `filename="..."`, urllib
    has decoded the header as latin-1, so undo that to recover real UTF-8 bytes. If the
    result is still garbage (some services, incl. Google Drive, send non-UTF-8 mojibake),
    return "" so the caller falls back to a clean generic name instead of showing junk.
    """
    cd = headers.get("Content-Disposition", "") or ""
    m = re.search(r"filename\*\s*=\s*([\w.\-]+)''([^;]+)", cd, re.I)
    if m:
        try:
            name = unquote(m.group(2), encoding=m.group(1) or "utf-8", errors="strict").strip()
            if name and not _looks_broken(name):
                return name
        except Exception:
            pass
    m = re.search(r'filename\s*=\s*"?([^";]+)"?', cd, re.I)
    if m:
        name = m.group(1).strip()
        try:  # undo the latin-1 header decode to recover the real UTF-8 bytes
            name = name.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return ""  # not UTF-8 — unrecoverable, let the caller use a generic name
        if name and not _looks_broken(name):
            return name
    return ""


def _is_blocked_ip(ip: str) -> bool:
    # SRS-5.1zzzzzzz561: chỉ cho địa chỉ công khai — dải CGNAT 100.64.0.0/10 (Tailscale, có máy 146) không `is_private` nên trước đây lọt.
    addr = ipaddress.ip_address(ip)
    addr = getattr(addr, "ipv4_mapped", None) or addr
    return not addr.is_global or addr.is_multicast or addr.is_reserved


def normalize_media_url(url: str) -> str:
    """Rewrite a Google Drive share link into its direct-download endpoint.

    `drive.google.com/file/d/<ID>/view`, `/open?id=<ID>`, `/uc?...id=<ID>` all become
    `drive.usercontent.google.com/download?id=<ID>&export=download&confirm=t` (the
    `confirm=t` skips Drive's large-file scan interstitial). Other URLs pass through.
    """
    p = urlparse(url)
    if (p.hostname or "").lower() in ("drive.google.com", "docs.google.com"):
        m = re.search(r"/file/d/([\w-]+)", p.path)
        file_id = m.group(1) if m else parse_qs(p.query).get("id", [None])[0]
        if file_id:
            return (
                f"https://drive.usercontent.google.com/download"
                f"?id={file_id}&export=download&confirm=t"
            )
    return url


def assert_public_url(url: str) -> None:
    """Validate scheme + host (SSRF) WITHOUT fetching. Raises FetchError if unsafe."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise FetchError(f"Chỉ chấp nhận http/https (không phải {parsed.scheme or 'rỗng'!r}).")
    host = parsed.hostname
    if not host:
        raise FetchError("URL không có hostname.")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port)
    except socket.gaierror as e:
        raise FetchError(f"Không phân giải được tên miền: {host}") from e
    for info in infos:
        ip = info[4][0]
        if _is_blocked_ip(ip):
            raise FetchError(f"Địa chỉ nội bộ bị chặn ({ip}).")


# SRS-5.1zzzzzzz460: trang rao / trang dự án trả 403 cho chuỗi "AOND/1.0" — đọc link trang web khách gửi thì xưng như trình duyệt.
TRINH_DUYET = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36")


def _doc_co_han(resp, toi_da: int, het_han: float) -> bytes:
    """Đọc thân phản hồi theo khối tới `toi_da` byte; quá mốc `het_han` (time.monotonic) thì ném FetchError (SRS-5.1zzzzzzz544). Mỗi lần
    đọc vẫn chịu `timeout` socket, nên tổng thời gian tối đa ≈ hạn tổng + một `timeout`."""
    khoi: list[bytes] = []
    con = toi_da
    # `read1`: tối đa MỘT lần gọi socket — `read(n)` chờ đủ n byte mới trả, máy chủ nhỏ giọt thì không bao giờ tới chỗ kiểm hạn.
    doc = getattr(resp, "read1", None) or resp.read
    while con > 0:
        if time.monotonic() > het_han:
            raise FetchError("Link tải quá chậm — em dừng tải.")
        b = doc(min(_KHOI_DOC, con))
        if not b:
            break
        khoi.append(b)
        con -= len(b)
    return b"".join(khoi)


def fetch_raw(url: str, *, max_bytes: int = 10 * 1024 * 1024, timeout: float = DEFAULT_TIMEOUT,
              user_agent: str = "AOND/1.0") -> tuple[bytes, str]:
    """Fetch ANY file's bytes + content-type with the same SSRF/redirect/size guards as
    fetch_media but WITHOUT the image/PDF allowlist — for data files (CSV/Excel/Sheets) and web pages."""
    url = normalize_media_url(url)
    assert_public_url(url)
    opener = _mo_an_toan()
    req = urllib.request.Request(url, headers={"User-Agent": user_agent, "Accept-Language": "vi-VN,vi;q=0.9"})
    het_han = time.monotonic() + _han_tong(timeout, max_bytes)
    dau = _HET_HAN.set(het_han)
    try:
        with opener.open(req, timeout=timeout) as resp:
            media_type = (resp.headers.get_content_type() or "").lower()
            data = _doc_co_han(resp, max_bytes + 1, het_han)
    except FetchError:
        raise
    except Exception as e:
        raise FetchError(f"Không tải được link: {e}") from e
    finally:
        _HET_HAN.reset(dau)
    if len(data) > max_bytes:
        raise FetchError(f"Tệp quá lớn (>{max_bytes // (1024 * 1024)}MB).")
    return data, media_type


class _ValidatingRedirect(urllib.request.HTTPRedirectHandler):
    """Follow redirects, but re-check each hop's host against the SSRF rules."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        assert_public_url(newurl)  # re-validate every hop (urllib caps the count)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# SRS-5.1zzzzzzz543 (audit ECC P2-15): `assert_public_url` phân giải tên miền MỘT lần để kiểm, rồi urllib phân giải LẦN HAI lúc kết nối — tên
# miền TTL 0 đổi IP giữa hai lần (DNS rebinding) là lọt vào 127.0.0.1 / mạng nội bộ. Nay kết nối đi qua `_tao_ket_noi_cong_khai`: phân giải,
# kiểm MỌI địa chỉ, rồi nối thẳng tới chính địa chỉ đã kiểm (TLS vẫn dùng tên miền cho SNI / kiểm chứng thư). `assert_public_url` giữ làm
# lớp chặn sớm (lời lỗi rõ hơn, kiểm cả từng bước chuyển hướng).
def _tao_ket_noi_cong_khai(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None, **_kw):
    host, port = address
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise FetchError(f"Không phân giải được tên miền: {host}") from e
    for info in infos:
        if _is_blocked_ip(info[4][0]):
            raise FetchError(f"Địa chỉ nội bộ bị chặn ({info[4][0]}).")
    loi: OSError | None = None
    for fam, kieu, proto, _ten, dia_chi in infos:
        s = socket.socket(fam, kieu, proto)
        try:
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                s.settimeout(_con_han(timeout))
            if source_address:
                s.bind(source_address)
            s.connect(dia_chi)
            return s
        except OSError as e:
            loi = e
            s.close()
    raise loi or OSError(f"không kết nối được {host}")


# SRS-5.1zzzzzzz561: hạn tổng của SRS-544 chỉ tính phần THÂN — máy chủ nhỏ giọt dòng tiêu đề, hay chuỗi chuyển hướng chậm, vẫn giữ luồng và
# khoá lượt của khách. Mốc của lần tải đặt ở `_HET_HAN`; mọi lần nối / đọc socket (tiêu đề, thân, từng bước chuyển hướng) đều tính vào đó.
_HET_HAN: contextvars.ContextVar[float | None] = contextvars.ContextVar("het_han_tai", default=None)


def _con_han(timeout: float | None) -> float | None:
    het = _HET_HAN.get()
    if het is None:
        return timeout
    con = het - time.monotonic()
    if con <= 0:
        raise FetchError("Link tải quá chậm — em dừng tải.")
    return con if timeout is None else min(timeout, con)


class _DocSocket(io.RawIOBase):
    def __init__(self, sock: socket.socket):
        super().__init__()
        self._sock, self._raw, self._han = sock, sock.makefile("rb", buffering=0), sock.gettimeout()

    def readable(self) -> bool:
        return True

    def readinto(self, b) -> int | None:
        self._sock.settimeout(_con_han(self._han))
        return self._raw.readinto(b)

    def close(self) -> None:
        if not self.closed:
            self._raw.close()
        super().close()


class _PhanHoi(http.client.HTTPResponse):
    def __init__(self, sock, *a, **kw):
        super().__init__(sock, *a, **kw)
        self.fp.close()
        self.fp = io.BufferedReader(_DocSocket(sock))


class _KetNoiHTTP(http.client.HTTPConnection):
    response_class = _PhanHoi

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._create_connection = _tao_ket_noi_cong_khai


class _KetNoiHTTPS(http.client.HTTPSConnection):
    response_class = _PhanHoi

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._create_connection = _tao_ket_noi_cong_khai


class _HTTPCongKhai(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_KetNoiHTTP, req)


class _HTTPSCongKhai(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_KetNoiHTTPS, req, context=self._context)


def _mo_an_toan() -> urllib.request.OpenerDirector:
    """Opener chung: chỉ nối tới địa chỉ công khai đã kiểm + kiểm lại mỗi bước chuyển hướng. Không dùng proxy môi trường (proxy nội bộ sẽ
    bị chặn và lại là một lần phân giải khác)."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _HTTPCongKhai, _HTTPSCongKhai, _ValidatingRedirect)


def fetch_media(
    url: str, *, max_bytes: int = DEFAULT_MAX_BYTES, timeout: float = DEFAULT_TIMEOUT
) -> FetchedMedia:
    """Fetch an image/PDF URL with guardrails. Raises FetchError on any problem."""
    if is_drive_folder(url):
        raise FetchError(
            "Đây là link THƯ MỤC Drive (nhiều file), không phải một file ảnh/PDF. "
            "Anh/chị gửi từng ảnh/file hoặc link từng tấm giúp em nhé."
        )
    url = normalize_media_url(url)
    assert_public_url(url)
    opener = _mo_an_toan()
    req = urllib.request.Request(url, headers={"User-Agent": "AOND/1.0"})
    het_han = time.monotonic() + _han_tong(timeout, max_bytes)
    dau = _HET_HAN.set(het_han)
    try:
        with opener.open(req, timeout=timeout) as resp:
            declared = (resp.headers.get_content_type() or "").lower()
            filename = _filename_from_headers(resp.headers)
            data = _doc_co_han(resp, max_bytes + 1, het_han)  # one over the cap to detect oversize
    except FetchError:
        raise
    except Exception as e:  # urllib raises many error types
        raise FetchError(f"Không tải được link: {e}") from e
    finally:
        _HET_HAN.reset(dau)
    # Trust the declared type only if it's allowed; otherwise sniff the magic bytes — Drive
    # serves real PDFs/images as 'application/octet-stream', so the header alone would reject.
    media_type = declared if declared in ALLOWED_TYPES else (sniff_media_type(data) or "")
    if media_type not in ALLOWED_TYPES:
        if declared in ("text/html", "application/xhtml+xml"):
            raise FetchError("Link dẫn tới trang xem/đăng nhập, không phải file ảnh/PDF trực tiếp.")
        raise FetchError(f"Loại tệp không hỗ trợ: {declared or 'không rõ'}.")
    if len(data) > max_bytes:
        raise FetchError(f"Tệp quá lớn (>{max_bytes // (1024 * 1024)}MB).")
    return FetchedMedia(
        data=data,
        media_type=media_type,
        filename=filename or _url_basename(url),
    )
