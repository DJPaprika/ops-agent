"""基于标准库 http.server 的本地 Web 服务。

提供静态页面、只读查询接口与 SSE 聊天流；不引入任何第三方框架。
"""

from __future__ import annotations

import json
import posixpath
import sys
import select
import socket
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, unquote, urlsplit

from agent.llm_client import ModelServiceError
from agent.storage import SessionBusy
from agent.tools.security_logs import strict_alert_object
from .access import AccessPolicy, IngestWindow, validate_binding

if TYPE_CHECKING:  # 仅用于类型标注，避免运行期与 agent 包耦合
    from agent.engine import AgentEngine
    from agent.ingest import AlertIngestor
    from agent.llm_client import LLMClient
    from agent.storage import SessionStore
    from agent.tools import ToolRegistry


class RequestError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _invalid_number(value: str):
    raise ValueError("不支持非有限数字")


STATIC_DIR = Path(__file__).resolve().parent / "static"

# 静态资源白名单：仅暴露样式与脚本，避免泄露其他文件。
STATIC_CONTENT_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
}


class OpsAgentHTTPServer(ThreadingHTTPServer):
    """携带应用依赖的 HTTP 服务，便于处理函数直接取用。"""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        engine: "AgentEngine",
        store: "SessionStore",
        registry: "ToolRegistry",
        llm: "LLMClient",
        static_dir: Path = STATIC_DIR,
        ingestor: "AlertIngestor | None" = None,
        project_root: Path | None = None,
        *,
        admin_token: str = "",
        public_origin: str = "",
        max_connections: int = 32,
        io_timeout: float = 10,
        max_chats: int = 2,
        ingest_per_minute: int = 60,
        ingest_bytes_per_minute: int = 32 * 1024 * 1024,
    ) -> None:
        validate_binding(server_address[0], admin_token, ingestor.config.token.strip() if ingestor else "")
        self.access = AccessPolicy(admin_token, public_origin)
        self.ingest_window = IngestWindow(ingest_per_minute, ingest_bytes_per_minute)
        if not (1 <= max_connections <= 256 and 0 < io_timeout <= 60 and 1 <= max_chats <= 16):
            raise ValueError("HTTP 并发或超时预算越界")
        self.io_timeout = io_timeout
        self._slots = threading.BoundedSemaphore(max_connections)
        self.chat_slots = threading.BoundedSemaphore(max_chats)
        self._active = threading.Condition()
        self._sockets: dict[socket.socket, float | None] = {}
        # 只由接收循环维护，拒绝请求不会再占用工作线程。
        self._rejected: dict[socket.socket, float] = {}
        super().__init__(server_address, OpsAgentRequestHandler)
        if not admin_token and self.server_address[0] != "127.0.0.1":
            self.server_close()
            raise ValueError("本地模式仅允许 127.0.0.1")
        self.engine = engine
        self.store = store
        self.registry = registry
        self.llm = llm
        self.static_dir = Path(static_dir).resolve()
        self.ingestor = ingestor
        self.project_root = Path(project_root).resolve() if project_root is not None else None

    def process_request(self, request, client_address):
        # 在分配线程之前申请连接配额。主循环不能等待客户端读取。
        if not self._slots.acquire(blocking=False):
            try:
                request.setblocking(False)
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                # Windows 在尚有未读请求时直接 close 会复位连接，丢掉 503。
                request.shutdown(socket.SHUT_WR)
                if len(self._rejected) >= 8:
                    oldest = next(iter(self._rejected))
                    del self._rejected[oldest]
                    self.close_request(oldest)
                self._rejected[request] = time.monotonic() + 0.25
            except OSError:
                self.close_request(request)
            return
        try:
            request.settimeout(self.io_timeout)
            with self._active:
                self._sockets[request] = time.monotonic() + self.io_timeout
            super().process_request(request, client_address)
        except BaseException:
            self._release(request)
            raise

    def _release(self, request):
        with self._active:
            self._sockets.pop(request, None)
            self._active.notify_all()
        self._slots.release()

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release(request)

    def body_received(self, request):
        with self._active:
            if request in self._sockets:
                self._sockets[request] = None

    def service_actions(self):
        # 对过载响应只做非阻塞回收。关闭对端或到达截止时间即释放。
        now = time.monotonic()
        for stream, end in list(self._rejected.items()):
            try:
                if end > now and stream.recv(16384):
                    continue
            except BlockingIOError:
                continue
            except OSError:
                pass
            del self._rejected[stream]
            self.close_request(stream)
        # 除单次 I/O 超时，还限制完整请求头与正文的总接收时间。
        with self._active:
            expired = [s for s, end in self._sockets.items() if end and end < now]
        for stream in expired:
            try:
                stream.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def server_close(self) -> None:
        for stream in self._rejected:
            self.close_request(stream)
        self._rejected.clear()
        super().server_close()

    def drain(self, timeout: float = 20.0) -> bool:
        self.store.cancel_all()
        with self._active:
            if self._active.wait_for(lambda: not self._sockets, timeout=timeout):
                return True
            for stream in self._sockets:
                try:
                    stream.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            return self._active.wait_for(lambda: not self._sockets, timeout=1.0)


class OpsAgentRequestHandler(BaseHTTPRequestHandler):
    """路由分发：静态页面、REST 接口与 SSE 聊天。"""

    protocol_version = "HTTP/1.1"
    server_version = "OpsAgent/0.2.1"

    # ---------- 基础工具 ----------

    def handle(self) -> None:
        try:
            super().handle()
        except (ConnectionError, TimeoutError):
            # 客户端也可能在错误响应尚未写完时主动离开。
            self.close_connection = True

    @property
    def app(self) -> OpsAgentHTTPServer:
        return self.server  # type: ignore[return-value]

    def log_message(self, format: str, *args: Any) -> None:
        # 访问日志只记地址与状态码，不记录查询串、令牌、请求体和控制字符。
        return

    def log_request(self, code="-", size="-") -> None:
        print(f"[web] {self.client_address[0]} {code}", file=sys.stderr)

    def end_headers(self) -> None:
        self.close_connection = True
        self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; "
                         "style-src 'self' 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'; "
                         "object-src 'none'; form-action 'self'")
        super().end_headers()

    def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, status: int, message: str) -> None:
        self._send_json({"ok": False, "error": message}, status=status)
        if self.command != "POST" or getattr(self, "_received", False):
            return
        # 拒收正文时先交付错误响应，再有限清空传输缓冲，避免 Windows 直接复位连接。
        try:
            self.connection.shutdown(socket.SHUT_WR)
            deadline = time.monotonic() + 0.1
            left = 256 * 1024
            while left and (budget := deadline - time.monotonic()) > 0:
                self.connection.settimeout(budget)
                block = self.connection.recv(min(16384, left))
                if not block:
                    break
                left -= len(block)
        except OSError:
            pass

    def _read_json_body(self, max_bytes: int = 16384, *, ingest: bool = False) -> Any:
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1:
            raise RequestError(400, "需要唯一的 Content-Length，不支持分块上传")
        if not lengths[0].isascii() or not lengths[0].isdigit() or len(lengths[0]) > 12:
            raise RequestError(400, "Content-Length 非法")
        length = int(lengths[0])
        if length > max_bytes:
            raise RequestError(413, "请求体超出上限")
        if length and (self.headers.get_content_type() != "application/json" or
                       len(self.headers.get_all("Content-Type", [])) != 1):
            raise RequestError(415, "仅接受 application/json")
        if ingest and not self.app.ingest_window.allow(length):
            raise RequestError(429, "超过每分钟接入批次或字节配额")
        raw = self.rfile.read(length)
        self._received = True
        self.app.body_received(self.connection)
        if len(raw) != length:
            raise RequestError(400, "请求正文不完整")
        if length == 0:
            return {}
        try:
            data = json.loads(
                raw.decode("utf-8"), parse_constant=_invalid_number,
                object_pairs_hook=strict_alert_object if ingest else None,
            )
            # JSON 转义的孤立代理项和浮点溢出不能交给持久化层或 SSE。
            json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (ValueError, RecursionError) as exc:
            raise RequestError(400, "无效的 UTF-8 JSON") from exc
        if not isinstance(data, dict) and not (ingest and isinstance(data, list)):
            raise RequestError(400, "请求体结构错误")
        return data

    def _dispatch(self) -> None:
        try:
            if not self.app.access.trusted_request(self.headers, self.connection.getsockname()):
                raise RequestError(403, "请求来源或主机不受信任")
            parsed = urlsplit(self.path)
            path = parsed.path
            if parsed.scheme or parsed.netloc:
                raise RequestError(400, "请求目标无效")
            method = self.command
            if method != "POST":
                self.app.body_received(self.connection)
            if method == "GET":
                if path in ("/", "/index.html"):
                    return self._serve_index()
                if path.startswith("/static/"):
                    return self._serve_static(path[len("/static/"):])
                if path == "/api/live":
                    return self._send_json({"ok": True, "server": "ops-agent"})
            if method == "POST" and path == "/api/ingest/alerts":
                return self._handle_ingest_alerts(parsed.query)
            if not self.app.access.authorized(self.headers, self.server.server_port):
                raise RequestError(401, "需要有效的管理凭据")
            if method == "GET":
                if path in ("/api/health", "/api/ready"):
                    return self._handle_health(ready=path == "/api/ready")
                if path == "/api/llm/config":
                    return self._handle_get_llm_config()
                if path == "/api/ingest/files":
                    return self._handle_list_ingest_files()
                if path == "/api/tools":
                    return self._send_json({"tools": self.app.registry.list_specs()})
                if path == "/api/sessions":
                    return self._send_json({"sessions": self.app.store.list_sessions()})
                if path.startswith("/api/sessions/"):
                    return self._handle_get_session(path[len("/api/sessions/"):], parsed.query)
            elif method == "POST":
                if path == "/api/sessions":
                    return self._handle_create_session()
                if path == "/api/chat":
                    return self._handle_chat()
                if path == "/api/llm/config":
                    return self._handle_update_llm_config()
            elif method == "DELETE" and path.startswith("/api/sessions/"):
                return self._handle_delete_session(path[len("/api/sessions/"):])
            raise RequestError(404, "未知路径")
        except RequestError as exc:
            self._send_error_json(exc.status, str(exc))
        except SessionBusy as exc:
            self._send_error_json(409, str(exc))
        except ValueError as exc:
            self._send_error_json(400, str(exc))
        except TimeoutError:
            self._send_error_json(408, "请求超时")
        except ConnectionError:
            self.close_connection = True
        except Exception as exc:
            print(f"[web] 请求失败 {type(exc).__name__}", file=sys.stderr)
            self._send_error_json(500, "服务内部错误")

    do_GET = do_POST = do_DELETE = _dispatch

    # ---------- 静态资源 ----------

    def _serve_index(self) -> None:
        index_path = self.app.static_dir / "index.html"
        if not index_path.is_file():
            self._send_error_json(HTTPStatus.NOT_FOUND, "缺少 web/static/index.html")
            return
        body = index_path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if self.app.access.local_cookie:
            self.send_header("Set-Cookie", f"ops_local_{self.server.server_port}={self.app.access.local_cookie}; "
                             "Path=/api; HttpOnly; SameSite=Strict")
        self.end_headers()
        self.wfile.write(body)

    def _serve_static(self, relative: str) -> None:
        # 先解码再做规范化，避免 %2e%2e 绕过；任何越界请求直接拒绝。
        decoded = unquote(relative).replace("\\", "/")
        normalized = posixpath.normpath(decoded)
        if decoded != normalized or normalized not in {"app.js", "style.css"}:
            self._send_error_json(HTTPStatus.NOT_FOUND, "资源不存在")
            return
        suffix = Path(normalized).suffix.lower()
        content_type = STATIC_CONTENT_TYPES.get(suffix)
        if content_type is None:
            self._send_error_json(HTTPStatus.NOT_FOUND, "资源不存在")
            return
        target = (self.app.static_dir / normalized).resolve()
        if not target.is_relative_to(self.app.static_dir) or not target.is_file():
            self._send_error_json(HTTPStatus.NOT_FOUND, "资源不存在")
            return
        body = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    # ---------- API ----------

    def _handle_health(self, *, ready: bool = False) -> None:
        try:
            llm_health = self.app.llm.health_check()
        except Exception:
            llm_health = {"ok": False, "error": "模型探测失败"}
        if isinstance(llm_health, dict) and "config_version" not in llm_health:
            version_getter = getattr(self.app.llm, "get_config_version", None)
            if callable(version_getter):
                llm_health = {**llm_health, "config_version": version_getter()}
        storage_ok = self.app.store.healthy()
        available = storage_ok and bool(llm_health.get("ok")) and llm_health.get("verified") is not False
        self._send_json({"ok": available if ready else True, "server": "ops-agent",
                         "storage": storage_ok, "llm": llm_health}, 503 if ready and not available else 200)

    def _safe_public_llm_config(self) -> dict[str, Any]:
        getter = getattr(self.app.llm, "get_public_config", None)
        if callable(getter):
            return getter()
        cfg = getattr(self.app.llm, "config", None)
        return {
            "provider": getattr(cfg, "provider", "local"),
            "base_url": getattr(cfg, "base_url", ""),
            "model": getattr(cfg, "model", ""),
            "temperature": getattr(cfg, "temperature", 0.2),
            "timeout_seconds": getattr(cfg, "timeout_seconds", 120.0),
            "has_api_key": False,
            "api_key_masked": "local",
            "config_version": None,
        }

    def _handle_get_llm_config(self) -> None:
        self._send_json({"ok": True, "config": self._safe_public_llm_config()})

    def _handle_update_llm_config(self) -> None:
        updater = getattr(self.app.llm, "configure_checked", None)
        if not callable(updater):
            self._send_error_json(HTTPStatus.NOT_IMPLEMENTED, "当前 LLM 客户端不支持动态切换配置")
            return
        payload = self._read_json_body()
        updated = updater(
            provider=payload.get("provider"),
            base_url=payload.get("base_url"),
            api_key=payload.get("api_key"),
            model=payload.get("model"),
            temperature=payload.get("temperature"),
            timeout_seconds=payload.get("timeout_seconds"),
        )
        self._send_json(updated)

    def _handle_list_ingest_files(self) -> None:
        ingestor = self.app.ingestor
        if ingestor is None:
            self._send_json(
                {
                    "ok": True,
                    "enabled": False,
                    "token_configured": False,
                    "endpoint": "/api/ingest/alerts",
                    "files": [],
                }
            )
            return
        self._send_json(
            {
                "ok": True,
                "enabled": bool(ingestor.config.enabled),
                "token_configured": bool((ingestor.config.token or "").strip()),
                "endpoint": "/api/ingest/alerts",
                "files": ingestor.list_files(project_root=self.app.project_root),
            }
        )

    def _handle_ingest_alerts(self, query_string: str) -> None:
        ingestor = self.app.ingestor
        if ingestor is None:
            self._send_error_json(HTTPStatus.SERVICE_UNAVAILABLE, "告警接入接口未启用")
            return
        if any(len(self.headers.get_all(name, [])) > 1 for name in ("Authorization", "X-API-Key")):
            raise RequestError(401, "重复的接入凭据")
        status_code, msg = ingestor.verify_token(
            self.headers.get("Authorization"),
            self.headers.get("X-API-Key"),
        )
        if status_code != HTTPStatus.OK:
            self._send_error_json(status_code, msg)
            return
        payload = self._read_json_body(
            max_bytes=ingestor.config.max_body_bytes,
            ingest=True,
        )
        params = parse_qs(query_string or "", max_num_fields=16)
        source_override = params.get("source", [None])[0]
        result = ingestor.ingest(
            payload,
            source_override=source_override,
            project_root=self.app.project_root,
        )
        self._send_json(result, status=HTTPStatus.CREATED)

    def _handle_create_session(self) -> None:
        payload = self._read_json_body()
        title = payload.get("title") or "新会话"
        if not isinstance(title, str) or len(title) > 256:
            raise ValueError("标题必须为 256 字以内的字符串")
        session = self.app.store.create_session(title.strip() or "新会话")
        self._send_json(session, status=HTTPStatus.CREATED)

    def _handle_get_session(self, session_id: str, query: str) -> None:
        raw_before = parse_qs(query, max_num_fields=8).get("before", [None])[0]
        if raw_before is not None and (not raw_before.isdecimal() or len(raw_before) > 18):
            raise RequestError(400, "分页参数无效")
        session = self.app.store.get_session(unquote(session_id), limit=40,
                                             before=int(raw_before) if raw_before else None)
        if session is None:
            self._send_error_json(HTTPStatus.NOT_FOUND, "会话不存在")
            return
        self._send_json(session)

    def _handle_delete_session(self, session_id: str) -> None:
        deleted = self.app.store.delete_session(unquote(session_id))
        if not deleted:
            self._send_error_json(HTTPStatus.NOT_FOUND, "会话不存在")
            return
        self._send_json({"ok": True, "deleted": unquote(session_id)})

    # ---------- SSE 聊天 ----------

    def _start_sse(self) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

    def _write_event(self, event: dict[str, Any]) -> bool:
        """写入一帧 SSE；客户端断开时返回 False 而非抛异常。"""
        try:
            data = json.dumps(event, ensure_ascii=False, default=str)
            self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, ValueError):
            # 客户端提前断开或连接已关闭时静默停止推送
            return False

    def _handle_chat(self) -> None:
        payload = self._read_json_body(max_bytes=65536)
        message = payload.get("message")
        session_id = payload.get("session_id")
        expected_version = payload.get("expected_config_version")
        if not isinstance(message, str) or not message.strip():
            raise RequestError(400, "message 不能为空")
        if len(message) > 12000:
            raise RequestError(413, "消息请控制在 12000 字符以内")
        if session_id is not None and not isinstance(session_id, str):
            raise RequestError(400, "session_id 必须是字符串")
        if expected_version is not None and (type(expected_version) is not int or expected_version < 1):
            raise RequestError(400, "expected_config_version 必须为正整数")
        snapshotter = getattr(self.app.llm, "snapshot_with_version", None)
        snap = snapshotter() if callable(snapshotter) else None
        if isinstance(snap, tuple) and len(snap) == 2:
            active_cfg, current_version = snap
        else:
            active_cfg, current_version = None, None
        if (expected_version is not None and current_version is not None
                and expected_version != current_version):
            self._send_json(
                {
                    "ok": False,
                    "code": "llm_config_changed",
                    "error": "模型配置已被其他操作更新，请确认当前目标模型后再重新发送",
                    "config": self._safe_public_llm_config(),
                },
                status=HTTPStatus.CONFLICT,
            )
            return
        if not self.app.chat_slots.acquire(blocking=False):
            raise RequestError(429, "分析任务已满，请稍后重试")
        try:
            session_id = session_id or self.app.store.create_session()["id"]
            try:
                with self.app.store.reserve(session_id) as stop:
                    self._stream_turn(session_id, message, stop, llm_config=active_cfg)
            except ValueError as exc:
                raise RequestError(404, "会话不存在") from exc
        finally:
            self.app.chat_slots.release()

    def _stream_turn(
        self,
        session_id: str,
        message: str,
        stop: threading.Event,
        *,
        llm_config: Any = None,
    ) -> None:
        self._start_sse()
        if not self._write_event({"type": "session", "session_id": session_id}):
            return
        write_lock = threading.Lock()
        finished = threading.Event()

        def disconnected() -> bool:
            try:
                readable = select.select([self.connection], [], [], 0)[0]
                return bool(readable and not self.connection.recv(1, socket.MSG_PEEK))
            except (ValueError, OSError):
                return True

        def on_event(event: dict[str, Any]) -> None:
            with write_lock:
                if disconnected() or not self._write_event(event):
                    stop.set()

        def watch() -> None:
            # 模型思考期间也检测断线，心跳与事件串行写入，避免交错。
            last = time.monotonic()
            while not finished.wait(0.25) and not stop.is_set():
                if disconnected():
                    stop.set()
                    return
                if time.monotonic() - last >= 10:
                    try:
                        with write_lock:
                            self.wfile.write(b": heartbeat\n\n")
                            self.wfile.flush()
                    except (OSError, ValueError):
                        stop.set()
                        return
                    last = time.monotonic()

        monitor = threading.Thread(target=watch, name="ops-stream-watch", daemon=True)
        monitor.start()
        try:
            if llm_config is not None:
                self.app.engine.run_turn(
                    session_id, message, on_event=on_event, reservation=stop, llm_config=llm_config
                )
            else:
                self.app.engine.run_turn(session_id, message, on_event=on_event, reservation=stop)
        except Exception as exc:
            print(f"[web] 分析失败 {type(exc).__name__}", file=sys.stderr)
            if not stop.is_set():
                message = (str(exc) if isinstance(exc, ModelServiceError)
                           else "模型连接失败或分析未完成，请检查服务状态并重试")
                on_event({"type": "error", "message": message})
        finally:
            finished.set()
            monitor.join(timeout=self.app.io_timeout + 0.5)


def create_server(
    host: str,
    port: int,
    engine: "AgentEngine",
    store: "SessionStore",
    registry: "ToolRegistry",
    llm: "LLMClient",
    ingestor: "AlertIngestor | None" = None,
    project_root: Path | None = None,
    **options: Any,
) -> OpsAgentHTTPServer:
    """创建并返回尚未启动的 HTTP 服务实例（调用方负责 serve_forever）。"""
    return OpsAgentHTTPServer(
        (host, int(port)),
        engine=engine,
        store=store,
        registry=registry,
        llm=llm,
        ingestor=ingestor,
        project_root=project_root,
        **options,
    )
