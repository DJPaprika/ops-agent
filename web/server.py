"""基于标准库 http.server 的本地 Web 服务。

提供静态页面、只读查询接口与 SSE 聊天流；不引入任何第三方框架。
"""

from __future__ import annotations

import json
import posixpath
import sys
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, unquote, urlparse

if TYPE_CHECKING:  # 仅用于类型标注，避免运行期与 agent 包耦合
    from agent.engine import AgentEngine
    from agent.ingest import AlertIngestor
    from agent.llm_client import LLMClient
    from agent.storage import SessionStore
    from agent.tools import ToolRegistry


class PayloadTooLargeError(ValueError):
    """请求体体积超过上限时抛出，映射为 HTTP 413。"""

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
    ) -> None:
        super().__init__(server_address, OpsAgentRequestHandler)
        self.engine = engine
        self.store = store
        self.registry = registry
        self.llm = llm
        self.static_dir = Path(static_dir).resolve()
        self.ingestor = ingestor
        self.project_root = Path(project_root).resolve() if project_root is not None else None


class OpsAgentRequestHandler(BaseHTTPRequestHandler):
    """路由分发：静态页面、REST 接口与 SSE 聊天。"""

    protocol_version = "HTTP/1.1"
    server_version = "OpsAgent/1.0"

    # ---------- 基础工具 ----------

    @property
    def app(self) -> OpsAgentHTTPServer:
        return self.server  # type: ignore[return-value]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        sys.stderr.write("[web] %s - %s\n" % (self.address_string(), format % args))

    def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, status: int, message: str) -> None:
        self._send_json({"ok": False, "error": message}, status=status)

    def _read_json_body(
        self,
        max_bytes: int | None = None,
        allow_list: bool = False,
    ) -> Any:
        """读取并解析请求体，空体视为空对象；格式错误抛 ValueError，超限抛 PayloadTooLargeError。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError as exc:
            raise ValueError("Content-Length 非法") from exc
        if length < 0:
            raise ValueError("Content-Length 非法")
        if max_bytes is not None and length > max_bytes:
            raise PayloadTooLargeError(f"请求体过大（{length} > {max_bytes} 字节）")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        if max_bytes is not None and len(raw) > max_bytes:
            raise PayloadTooLargeError(f"请求体过大（{len(raw)} > {max_bytes} 字节）")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"请求体不是合法 JSON: {exc}") from exc
        if allow_list:
            if not isinstance(data, (dict, list)):
                raise ValueError("请求体必须是 JSON 对象或数组")
            return data
        if not isinstance(data, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return data

    # ---------- 路由 ----------

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                self._serve_index()
            elif path.startswith("/static/"):
                self._serve_static(path[len("/static/"):])
            elif path == "/api/health":
                self._handle_health()
            elif path == "/api/llm/config":
                self._handle_get_llm_config()
            elif path == "/api/ingest/files":
                self._handle_list_ingest_files()
            elif path == "/api/tools":
                self._send_json({"tools": self.app.registry.list_specs()})
            elif path == "/api/sessions":
                self._send_json({"sessions": self.app.store.list_sessions()})
            elif path.startswith("/api/sessions/"):
                self._handle_get_session(path[len("/api/sessions/"):])
            else:
                self._send_error_json(HTTPStatus.NOT_FOUND, f"未知路径: {path}")
        except Exception as exc:  # pragma: no cover - 兜底避免连接悬挂
            traceback.print_exc()
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path == "/api/sessions":
                self._handle_create_session()
            elif path == "/api/chat":
                self._handle_chat()
            elif path == "/api/llm/config":
                self._handle_update_llm_config()
            elif path == "/api/ingest/alerts":
                self._handle_ingest_alerts(parsed.query)
            else:
                self._send_error_json(HTTPStatus.NOT_FOUND, f"未知路径: {path}")
        except PayloadTooLargeError as exc:
            self._send_error_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, str(exc))
        except ValueError as exc:
            self._send_error_json(HTTPStatus.BAD_REQUEST, str(exc))
        except Exception as exc:  # pragma: no cover - 兜底避免连接悬挂
            traceback.print_exc()
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

    def do_DELETE(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            if path.startswith("/api/sessions/"):
                self._handle_delete_session(path[len("/api/sessions/"):])
            else:
                self._send_error_json(HTTPStatus.NOT_FOUND, f"未知路径: {path}")
        except Exception as exc:  # pragma: no cover - 兜底避免连接悬挂
            traceback.print_exc()
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc))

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
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _serve_static(self, relative: str) -> None:
        # 先解码再做规范化，避免 %2e%2e 绕过；任何越界请求直接拒绝。
        decoded = unquote(relative).replace("\\", "/")
        normalized = posixpath.normpath(decoded)
        if normalized.startswith("../") or normalized in ("..", ".") or "/" in normalized:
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

    def _handle_health(self) -> None:
        try:
            llm_health = self.app.llm.health_check()
        except Exception as exc:
            llm_health = {"ok": False, "error": str(exc)}
        self._send_json({"ok": True, "server": "ops-agent", "llm": llm_health})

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
        }

    def _handle_get_llm_config(self) -> None:
        self._send_json({"ok": True, "config": self._safe_public_llm_config()})

    def _handle_update_llm_config(self) -> None:
        updater = getattr(self.app.llm, "update_config", None)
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
        try:
            health = self.app.llm.health_check()
        except Exception as exc:
            health = {"ok": False, "error": str(exc)}
        self._send_json({"ok": True, "config": updated, "health": health})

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
        status_code, msg = ingestor.verify_token(
            self.headers.get("Authorization"),
            self.headers.get("X-API-Key"),
        )
        if status_code != HTTPStatus.OK:
            self._send_error_json(status_code, msg)
            return
        payload = self._read_json_body(
            max_bytes=ingestor.config.max_body_bytes,
            allow_list=True,
        )
        params = parse_qs(query_string or "")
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
        if not isinstance(title, str):
            raise ValueError("title 必须是字符串")
        session = self.app.store.create_session(title.strip() or "新会话")
        self._send_json(session, status=HTTPStatus.CREATED)

    def _handle_get_session(self, session_id: str) -> None:
        session = self.app.store.get_session(unquote(session_id))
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
        self.send_header("Connection", "close")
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
        payload = self._read_json_body()
        message = payload.get("message")
        session_id = payload.get("session_id")
        if not isinstance(message, str) or not message.strip():
            raise ValueError("message 不能为空")
        if session_id in (None, ""):
            session = self.app.store.create_session()
            session_id = session["id"]
        elif not isinstance(session_id, str):
            raise ValueError("session_id 必须是字符串")
        elif self.app.store.get_session(session_id) is None:
            self._send_error_json(HTTPStatus.NOT_FOUND, "会话不存在")
            return

        self._start_sse()
        connected = self._write_event({"type": "session", "session_id": session_id})

        def on_event(event: dict[str, Any]) -> None:
            nonlocal connected
            if connected:
                connected = self._write_event(event)

        try:
            self.app.engine.run_turn(session_id, message, on_event=on_event)
        except Exception as exc:  # 引擎异常也通过 SSE 告知前端
            traceback.print_exc()
            if connected:
                self._write_event({"type": "error", "message": str(exc)})


def create_server(
    host: str,
    port: int,
    engine: "AgentEngine",
    store: "SessionStore",
    registry: "ToolRegistry",
    llm: "LLMClient",
    ingestor: "AlertIngestor | None" = None,
    project_root: Path | None = None,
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
    )
