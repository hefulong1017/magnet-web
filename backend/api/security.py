"""安全辅助：HTTP Basic 口令、同源校验、按 IP 并发解析限流。"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import time
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from ..core.errors import AppError

AUTH_COOKIE = "mw_session"
SESSION_TTL_SECONDS = 7 * 24 * 3600


def basic_auth_ok(header: str | None, expected_password: str) -> bool:
    """校验 HTTP Basic。用户名不限（建议 magnet），口令使用恒定时间比较。"""
    if not expected_password:
        return True
    if not header or not header.lower().startswith("basic "):
        return False
    token = header.split(" ", 1)[1].strip()
    try:
        decoded = base64.b64decode(token, validate=True).decode("utf-8", errors="strict")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return False
    if ":" not in decoded:
        return False
    _, password = decoded.split(":", 1)
    return hmac.compare_digest(password.encode("utf-8"), expected_password.encode("utf-8"))


def same_origin_ok(origin: str | None, host_header: str | None) -> bool:
    """浏览器对跨站写请求会带 Origin；若存在且与 Host 不一致则拒绝（CSRF 防护）。"""
    if not origin:
        return True
    if origin == "null":
        return False
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    return bool(host_header) and parsed.netloc.lower() == host_header.lower()


class ParseLimiter:
    """每个 IP 同时进行的解析/添加任务数上限，防止少量客户端耗尽资源。"""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._counts: dict[str, int] = {}

    @asynccontextmanager
    async def slot(self, ip: str, limit: int):
        async with self._lock:
            current = self._counts.get(ip, 0)
            if current >= limit:
                raise AppError(
                    "TOO_MANY_PARSES",
                    f"同时解析的任务过多（每 IP 上限 {limit} 个），请等待当前解析完成后再试。",
                    429,
                )
            self._counts[ip] = current + 1
        try:
            yield
        finally:
            async with self._lock:
                left = self._counts.get(ip, 1) - 1
                if left <= 0:
                    self._counts.pop(ip, None)
                else:
                    self._counts[ip] = left

    def snapshot(self) -> dict[str, int]:
        return dict(self._counts)


SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; media-src 'self' blob:; connect-src 'self'; "
        "worker-src 'self' blob:; font-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
    ),
}

def make_session_token(password: str, now: float | None = None, ttl: int = SESSION_TTL_SECONDS) -> str:
    """生成无状态登录 Cookie：过期时间 + 以口令为密钥的 HMAC；改口令后旧 Cookie 自动失效。"""
    expires = int((time.time() if now is None else now) + ttl)
    payload = str(expires).encode("ascii")
    signature = hmac.new(password.encode("utf-8"), b"magnet-web-session:" + payload, hashlib.sha256).hexdigest()
    return f"{expires}.{signature}"


def session_token_ok(token: str | None, password: str, now: float | None = None) -> bool:
    if not token or not password or "." not in token:
        return False
    expires_raw, _, signature = token.partition(".")
    if not expires_raw.isdigit():
        return False
    if int(expires_raw) < int(time.time() if now is None else now):
        return False
    expected = hmac.new(
        password.encode("utf-8"), b"magnet-web-session:" + expires_raw.encode("ascii"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(signature, expected)


def is_request_authenticated(request, password: str) -> bool:
    """同时接受 HTTP Basic（curl/命令行）与登录页写入的 HttpOnly Cookie（浏览器播放/下载）。"""
    if not password:
        return True
    if basic_auth_ok(request.headers.get("authorization"), password):
        return True
    return session_token_ok(request.cookies.get(AUTH_COOKIE), password)
