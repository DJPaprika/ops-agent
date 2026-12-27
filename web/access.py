"""集中校验监听地址、浏览器来源和两类凭据。"""

from __future__ import annotations

import hmac
import secrets
import threading
import time
from collections import deque
from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlsplit


def validate_binding(host: str, admin: str, ingest: str = "") -> None:
    if not admin:
        if host.lower() not in {"localhost", "127.0.0.1"}:
            raise ValueError("非回环监听必须配置 OPS_AGENT_ADMIN_TOKEN")
        return
    if (len(admin) < 24 or not admin.isascii() or not admin.isprintable() or " " in admin
            or admin.lower().startswith(("change-me", "changeme", "replace", "<your", "your_"))):
        raise ValueError("管理令牌须为至少 24 位独立的可打印 ASCII 字符，不能含空格或示例值")
    if admin == ingest:
        raise ValueError("管理与接入令牌不可相同")


def validate_origin(public_origin: str, admin_token: str) -> str:
    origin = public_origin.removesuffix("/").lower()
    if not public_origin:
        return ""
    try:
        parsed = urlsplit(origin)
        valid = (admin_token and origin.isascii() and origin.isprintable()
                 and not any(c in origin for c in " ?#%\\")
                 and parsed.scheme == "https" and parsed.hostname and parsed.port != 0
                 and not parsed.netloc.endswith(":") and parsed.username is None and not parsed.path)
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("外部访问来源须为 HTTPS 根地址，且必须配置管理令牌")
    return origin.removesuffix(":443")


class AccessPolicy:
    def __init__(self, admin_token: str, public_origin: str):
        self.admin = admin_token
        self.local_cookie = "" if admin_token else secrets.token_urlsafe(32)
        self.public_origin = validate_origin(public_origin, admin_token)
        self.public_host = urlsplit(self.public_origin).netloc

    def trusted_request(self, headers, address: tuple[str, int]) -> bool:
        if len(headers.get_all("Host", [])) != 1 or len(headers.get_all("Origin", [])) > 1:
            return False
        host = headers.get("Host", "").lower()
        local, port = address[:2]
        suffix = f":{port}"
        names = {local}
        if local == "127.0.0.1" or self.admin:
            # Docker 端口映射后，容器所见的本地地址与宿主浏览器的 Host 不同。
            names.update(("localhost", "127.0.0.1"))
        allowed = {name + suffix for name in names}
        if port == 80:
            allowed.update(names)
        if self.public_host:
            allowed.add(self.public_host)
        if host not in allowed:
            return False
        origin = headers.get("Origin")
        if origin is None:
            return True
        origin = origin.lower()
        if host == self.public_host:
            return origin == self.public_origin
        return origin == f"http://{host}"

    def authorized(self, headers, port: int) -> bool:
        if self.admin:
            auth = headers.get_all("Authorization", [])
            if len(auth) != 1 or not auth[0].isascii():
                return False
            scheme, _, key = auth[0].partition(" ")
            return scheme.lower() == "bearer" and hmac.compare_digest(key, self.admin)
        # 本地单用户模式由同源首页发起；不同端口各有独立的随机会话凭据。
        if headers.get("Sec-Fetch-Site", "same-origin") not in ("none", "same-origin"):
            return False
        try:
            cookie = SimpleCookie(headers.get("Cookie", "")).get(f"ops_local_{port}")
        except CookieError:
            return False
        return bool(cookie and cookie.value.isascii() and hmac.compare_digest(cookie.value, self.local_cookie))


class IngestWindow:
    """整个接入令牌共享一分钟滑动窗口，不按可伪造的来源名分桶。"""

    def __init__(self, per_minute: int, bytes_per_minute: int):
        if not 1 <= per_minute <= 10000 or bytes_per_minute <= 0:
            raise ValueError("告警速率限制无效")
        self.limits = per_minute, bytes_per_minute
        self._lock = threading.Lock()
        self._events: deque[tuple[float, int]] = deque()
        self._used = 0

    def allow(self, size: int) -> bool:
        with self._lock:
            now = time.monotonic()
            while self._events and self._events[0][0] <= now - 60:
                self._used -= self._events.popleft()[1]
            if len(self._events) >= self.limits[0] or self._used + size > self.limits[1]:
                return False
            self._events.append((now, size))
            self._used += size
            return True
