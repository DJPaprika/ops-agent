"""新版 web.server.create_server 的 HTTP 安全边界集成回归测试。

全部用例仅使用标准库 unittest、http.client、临时 SessionStore 与 FakeLLM；
服务绑定真实环回地址的 0 号端口，HTTP 客户端直连 127.0.0.1，
不读取环境变量代理，不访问外部网络，也不启动项目入口或 Docker。
"""

from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from contextlib import closing
from email.message import Message
from pathlib import Path
from typing import Any

from agent.engine import AgentEngine
from agent.ingest import AlertIngestor, IngestConfig
from agent.llm_client import LLMResponse
from agent.storage import SessionStore
from agent.tools import ToolRegistry
from web import create_server
from web.access import AccessPolicy

# 管理令牌与接入令牌均为独立的可打印 ASCII 字符串，长度超过 24 位。
ADMIN_TOKEN = "OpsAgent-admin-token-0123456789"
INGEST_TOKEN = "OpsAgent-ingest-token-0123456789"
ADMIN_AUTH = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
INGEST_AUTH = {"Authorization": f"Bearer {INGEST_TOKEN}"}


class FakeLLM:
    """可控假模型：只记录调用次数，不发起任何真实网络请求。"""

    def __init__(self, *, ready: bool = False, verified: bool = True) -> None:
        self.ready = ready
        self.verified = verified
        self.health_calls = 0
        self.chat_calls = 0

    def health_check(self) -> dict[str, Any]:
        """返回可切换的就绪状态，供 /api/ready 用例断言。"""
        self.health_calls += 1
        if self.ready:
            return {"ok": True, "verified": self.verified, "models": ["fake-model"], "base_url": "http://fake/v1"}
        return {"ok": False, "verified": False, "error": "模型未就绪"}

    def chat(self, messages: list[dict[str, Any]], tools: Any = None, **kwargs: Any) -> LLMResponse:
        self.chat_calls += 1
        return LLMResponse(content="## 结论\n\n测试完成。", reasoning="", tool_calls=[], raw={})


class HttpGuardsIntegrationTest(unittest.TestCase):
    """真实环回服务下的管理鉴权、接入鉴权与请求边界回归测试。"""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = SessionStore(self.root / "http-guards.db")
        self.addCleanup(self.store.close)
        self.llm = FakeLLM()
        self.registry = ToolRegistry()
        self.engine = AgentEngine(self.llm, self.registry, self.store)
        self.target_dir = self.root / "logs" / "ingested"
        self.ingestor = self.make_ingestor(INGEST_TOKEN)
        self._servers: dict[Any, threading.Thread] = {}

    # ---------- 服务与请求辅助 ----------

    def make_ingestor(self, token: str) -> AlertIngestor:
        """构造使用指定令牌的告警接入器。"""
        return AlertIngestor(
            IngestConfig(
                enabled=True,
                token=token,
                target_dir=self.target_dir,
                max_body_bytes=2048,
                max_batch_size=20,
            )
        )

    def launch(self, *, admin_token: str = ADMIN_TOKEN, ingest_per_minute: int = 60) -> Any:
        """按新版签名启动绑定 0 号端口的环回服务，并登记自动清理。"""
        server = create_server(
            "127.0.0.1", 0, engine=self.engine, store=self.store, registry=self.registry,
            llm=self.llm, ingestor=self.ingestor, project_root=self.root,
            admin_token=admin_token, max_connections=32, io_timeout=10,
            ingest_per_minute=ingest_per_minute,
        )
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05},
            name="test-http-guards", daemon=True,
        )
        thread.start()
        self._servers[server] = thread
        self.addCleanup(self.stop_server, server)
        return server

    def stop_server(self, server: Any) -> None:
        """停止服务并等待服务线程退出；重复调用保持幂等。"""
        thread = self._servers.pop(server, None)
        if thread is None:
            return
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()

    @staticmethod
    def json_bytes(payload: Any) -> bytes:
        """把请求载荷序列化为 UTF-8 JSON 字节。"""
        return json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def send(self, server: Any, method: str, path: str, *, body: bytes | None = None,
             headers: dict[str, str] | None = None, host: str | None = None) -> tuple[int, Any, bytes]:
        """使用 http.client 直连环回服务，返回状态码、响应头与原始正文。"""
        req_headers = dict(headers or {})
        if host is not None:
            req_headers["Host"] = host
        with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as conn:
            conn.request(method, path, body=body, headers=req_headers)
            with conn.getresponse() as response:
                return response.status, response.headers, response.read()

    def request(self, server: Any, method: str, path: str, *, body: bytes | None = None,
                headers: dict[str, str] | None = None, host: str | None = None) -> tuple[int, dict[str, Any]]:
        """发送请求并解析 JSON 响应，空正文返回空字典。"""
        status, _, raw = self.send(server, method, path, body=body, headers=headers, host=host)
        return status, json.loads(raw.decode("utf-8")) if raw else {}

    def post_json(self, server: Any, path: str, payload: Any, auth: dict[str, str] | None = None,
                  content_type: str | None = "application/json") -> tuple[int, dict[str, Any]]:
        """以指定内容类型发送 JSON 载荷的 POST 请求。"""
        headers = dict(auth or {})
        if content_type is not None:
            headers["Content-Type"] = content_type
        return self.request(server, "POST", path, body=self.json_bytes(payload), headers=headers)

    def assert_status(self, server: Any, method: str, path: str, expected: int,
                      **kwargs: Any) -> dict[str, Any]:
        """发送请求并断言状态码，返回解析后的 JSON 响应。"""
        status, data = self.request(server, method, path, **kwargs)
        self.assertEqual(status, expected)
        return data

    def seed_session(self, title: str = "受保护会话") -> dict[str, Any]:
        """预置带历史消息的会话，便于验证越权请求不会改动聊天内容。"""
        session = self.store.create_session(title)
        self.store.add_message(session["id"], "user", "原始问题")
        self.store.add_message(session["id"], "assistant", "原始回答")
        return session

    def assert_store_untouched(self, sid: str, title: str) -> None:
        """断言越权请求未改动会话内容、会话标题与聊天调用次数。"""
        stored = self.store.get_session(sid)
        self.assertIsNotNone(stored)
        self.assertEqual([item["content"] for item in stored["messages"]], ["原始问题", "原始回答"])
        self.assertEqual([item["title"] for item in self.store.list_sessions()], [title])
        self.assertEqual(self.llm.chat_calls, 0)

    def ingest_files(self) -> list[Path]:
        """返回已落盘的接入文件列表，目录不存在时为空。"""
        return list(self.target_dir.glob("*.jsonl")) if self.target_dir.exists() else []

    def local_cookie(self, server: Any) -> tuple[str, str]:
        """访问首页取得本地模式 Cookie 键值对与完整 Set-Cookie 值。"""
        status, headers, _ = self.send(server, "GET", "/")
        self.assertEqual(status, 200)
        cookies = headers.get_all("Set-Cookie", [])
        self.assertEqual(len(cookies), 1)
        set_cookie = cookies[0]
        return set_cookie.split(";", 1)[0], set_cookie

    # ---------- 公开接口与就绪状态 ----------

    def test_live_is_public_and_does_not_call_model(self) -> None:
        server = self.launch()
        data = self.assert_status(server, "GET", "/api/live", 200)
        self.assertEqual(data, {"ok": True, "server": "ops-agent"})
        self.assertEqual(self.llm.health_calls, 0)
        self.assertEqual(self.llm.chat_calls, 0)
        # 即使附带管理令牌，公开存活探针也不应触发模型探测。
        data = self.assert_status(server, "GET", "/api/live", 200, headers=ADMIN_AUTH)
        self.assertTrue(data["ok"])
        self.assertEqual(self.llm.health_calls, 0)

    def test_ready_requires_admin_and_returns_503_when_model_not_ready(self) -> None:
        server = self.launch()
        # 未认证请求先被管理权限拦截，不得到达模型健康检查。
        self.assert_status(server, "GET", "/api/ready", 401)
        self.assertEqual(self.llm.health_calls, 0)
        # 模型未就绪时，管理令牌可访问但服务返回 503。
        data = self.assert_status(server, "GET", "/api/ready", 503, headers=ADMIN_AUTH)
        self.assertFalse(data["ok"])
        self.assertEqual(self.llm.health_calls, 1)
        # 模型恢复就绪后，/api/ready 返回 200。
        self.llm.ready = True
        data = self.assert_status(server, "GET", "/api/ready", 200, headers=ADMIN_AUTH)
        self.assertTrue(data["ok"])
        self.assertEqual(self.llm.health_calls, 2)

    # ---------- 管理与接入鉴权隔离 ----------

    def test_management_endpoints_require_bearer_admin(self) -> None:
        server = self.launch()
        sid = self.seed_session()["id"]
        routes = [
            ("GET", "/api/health", None),
            ("GET", "/api/ready", None),
            ("GET", "/api/llm/config", None),
            ("GET", "/api/ingest/files", None),
            ("GET", "/api/tools", None),
            ("GET", "/api/sessions", None),
            ("GET", f"/api/sessions/{sid}", None),
            ("POST", "/api/sessions", {"title": "越权会话"}),
            ("POST", "/api/chat", {"session_id": sid, "message": "越权消息"}),
            ("POST", "/api/llm/config", {"model": "越权模型"}),
            ("DELETE", f"/api/sessions/{sid}", None),
        ]
        bad_auths = [{}, INGEST_AUTH, {"Authorization": "Bearer wrong-admin-token-0123456789"}]
        for method, path, payload in routes:
            for auth in bad_auths:
                headers = dict(auth)
                body = None
                if payload is not None:
                    headers["Content-Type"] = "application/json"
                    body = self.json_bytes(payload)
                with self.subTest(method=method, path=path, auth=headers.get("Authorization", "missing")):
                    data = self.assert_status(server, method, path, 401, body=body, headers=headers)
                    self.assertFalse(data.get("ok", True))
        self.assert_store_untouched(sid, "受保护会话")
        self.assertEqual(self.llm.health_calls, 0)

    def test_unauthenticated_user_cannot_read_modify_or_delete_chat(self) -> None:
        server = self.launch()
        sid = self.seed_session("不可越权会话")["id"]
        cases = [
            ("GET", "/api/sessions", None),
            ("GET", f"/api/sessions/{sid}", None),
            ("POST", "/api/chat", {"session_id": sid, "message": "注入消息"}),
            ("POST", "/api/sessions", {"title": "注入会话"}),
            ("DELETE", f"/api/sessions/{sid}", None),
        ]
        for method, path, payload in cases:
            headers: dict[str, str] = {}
            body = None
            if payload is not None:
                headers["Content-Type"] = "application/json"
                body = self.json_bytes(payload)
            with self.subTest(method=method, path=path):
                self.assert_status(server, method, path, 401, body=body, headers=headers)
        self.assert_store_untouched(sid, "不可越权会话")

    def test_admin_and_ingest_tokens_are_isolated(self) -> None:
        server = self.launch()
        payload = {"host": "PC-01", "alert_type": "权限隔离测试"}
        # 接入接口不接受管理令牌，也拒绝缺令牌请求。
        status, _ = self.post_json(server, "/api/ingest/alerts", payload, ADMIN_AUTH)
        self.assertEqual(status, 401)
        status, _ = self.post_json(server, "/api/ingest/alerts", payload)
        self.assertEqual(status, 401)
        # 接入令牌不能访问任何管理接口。
        for path in ("/api/sessions", "/api/tools", "/api/health", "/api/ready"):
            self.assert_status(server, "GET", path, 401, headers=INGEST_AUTH)
        self.assertEqual(self.llm.health_calls, 0)
        # 接入令牌调用接入接口成功，管理令牌访问管理接口成功。
        status, accepted = self.post_json(server, "/api/ingest/alerts", payload, INGEST_AUTH)
        self.assertEqual(status, 201)
        self.assertTrue(accepted["ok"])
        self.assertEqual(accepted["accepted"], 1)
        listing = self.assert_status(server, "GET", "/api/sessions", 200, headers=ADMIN_AUTH)
        self.assertEqual(listing["sessions"], [])

    def test_non_ascii_token_returns_401(self) -> None:
        server = self.launch()
        payload = {"host": "PC-01", "alert_type": "非 ASCII 令牌测试"}
        # 管理接口：Authorization 含非 ASCII 字符时直接拒绝。
        self.assert_status(server, "GET", "/api/sessions", 401,
                           headers={"Authorization": "Bearer t\u00e9st-admin-token-0123456789"})
        # 接入接口：Authorization 与 X-API-Key 含非 ASCII 字符时均拒绝。
        self.assert_status(server, "POST", "/api/ingest/alerts", 401, body=self.json_bytes(payload),
                           headers={"Authorization": "Bearer t\u00e9st-ingest-token-0123456789",
                                    "Content-Type": "application/json"})
        self.assert_status(server, "POST", "/api/ingest/alerts", 401, body=self.json_bytes(payload),
                           headers={"X-API-Key": "t\u00e9st-ingest-token-0123456789",
                                    "Content-Type": "application/json"})
        self.assertEqual(self.store.list_sessions(), [])
        self.assertEqual(self.ingest_files(), [])

    # ---------- Host 与 Origin 边界 ----------

    def test_wrong_origin_is_rejected_with_403(self) -> None:
        server = self.launch()
        evil = {"Origin": "http://evil.example"}
        self.assert_status(server, "GET", "/api/sessions", 403, headers={**ADMIN_AUTH, **evil})
        # 公开探针同样要经过来源校验。
        self.assert_status(server, "GET", "/api/live", 403, headers=evil)
        # 正确的同源 Origin 应被放行。
        same_origin = {"Origin": f"http://127.0.0.1:{server.server_port}"}
        self.assert_status(server, "GET", "/api/sessions", 200, headers={**ADMIN_AUTH, **same_origin})

    def test_wrong_host_is_rejected_with_403(self) -> None:
        server = self.launch()
        for wrong_host in ("evil.example", "127.0.0.1", "localhost"):
            with self.subTest(host=wrong_host):
                self.assert_status(server, "GET", "/api/sessions", 403, headers=ADMIN_AUTH, host=wrong_host)
        # 带真实端口的环回 Host 应被放行。
        correct_host = f"127.0.0.1:{server.server_port}"
        self.assert_status(server, "GET", "/api/sessions", 200, headers=ADMIN_AUTH, host=correct_host)

    # ---------- 请求体格式与大小边界 ----------

    def test_non_json_post_returns_415(self) -> None:
        server = self.launch()
        payload = {"title": "非 JSON 内容类型"}
        # 非 application/json 的 POST 被拒绝。
        status, _ = self.post_json(server, "/api/sessions", payload, ADMIN_AUTH, content_type="text/plain")
        self.assertEqual(status, 415)
        # 带正文但缺少 Content-Type 同样返回 415。
        status, _ = self.post_json(server, "/api/sessions", payload, ADMIN_AUTH, content_type=None)
        self.assertEqual(status, 415)
        # 接入接口遵循同一 JSON 内容类型限制。
        ingest_payload = {"host": "PC-01", "alert_type": "格式测试"}
        status, _ = self.post_json(server, "/api/ingest/alerts", ingest_payload, INGEST_AUTH,
                                   content_type="text/plain")
        self.assertEqual(status, 415)
        self.assertEqual(self.store.list_sessions(), [])
        self.assertEqual(self.ingest_files(), [])

    def test_chat_body_over_64k_returns_413(self) -> None:
        server = self.launch()
        payload = self.json_bytes({"message": "a" * 70000})
        self.assertGreater(len(payload), 64 * 1024)
        data = self.assert_status(server, "POST", "/api/chat", 413, body=payload,
                                  headers={**ADMIN_AUTH, "Content-Type": "application/json"})
        self.assertFalse(data["ok"])
        self.assertEqual(self.store.list_sessions(), [])
        self.assertEqual(self.llm.chat_calls, 0)

    def test_session_body_over_16k_returns_413(self) -> None:
        server = self.launch()
        payload = self.json_bytes({"title": "t" * 17000})
        self.assertGreater(len(payload), 16 * 1024)
        data = self.assert_status(server, "POST", "/api/sessions", 413, body=payload,
                                  headers={**ADMIN_AUTH, "Content-Type": "application/json"})
        self.assertFalse(data["ok"])
        self.assertEqual(self.store.list_sessions(), [])

    def test_ingest_body_over_limit_returns_413(self) -> None:
        server = self.launch()
        payload = self.json_bytes({"host": "PC-01", "detail": "x" * 4096})
        self.assertGreater(len(payload), self.ingestor.config.max_body_bytes)
        data = self.assert_status(server, "POST", "/api/ingest/alerts", 413, body=payload,
                                  headers={**INGEST_AUTH, "Content-Type": "application/json"})
        self.assertFalse(data["ok"])
        self.assertEqual(self.ingest_files(), [])

    def test_ingest_rate_limit_returns_429(self) -> None:
        server = self.launch(ingest_per_minute=2)
        for index in range(2):
            payload = {"host": f"PC-0{index}", "alert_type": "频控测试"}
            status, data = self.post_json(server, "/api/ingest/alerts", payload, INGEST_AUTH)
            self.assertEqual(status, 201)
            self.assertTrue(data["ok"])
        # 第三次请求超过每分钟接入批次配额，返回 429。
        payload = {"host": "PC-02", "alert_type": "频控测试"}
        status, data = self.post_json(server, "/api/ingest/alerts", payload, INGEST_AUTH)
        self.assertEqual(status, 429)
        self.assertFalse(data["ok"])
        files = self.ingest_files()
        self.assertTrue(files)
        total_lines = sum(len(path.read_text(encoding="utf-8").splitlines()) for path in files)
        self.assertEqual(total_lines, 2)

    # ---------- 生命周期与启动校验 ----------

    def test_closed_server_rejects_new_connections(self) -> None:
        server = self.launch()
        port = server.server_port
        self.assert_status(server, "GET", "/api/live", 200)
        self.stop_server(server)
        # 关闭后的监听端口应提前拒绝新建连接，而不是继续挂起请求。
        with self.assertRaises(OSError):
            with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=2)) as conn:
                conn.request("GET", "/api/live")
                with conn.getresponse() as response:
                    response.read()

    def test_non_loopback_without_admin_token_rejected(self) -> None:
        for host in ("0.0.0.0", "192.0.2.10"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                create_server(
                    host, 0, engine=self.engine, store=self.store, registry=self.registry,
                    llm=self.llm, admin_token="", max_connections=32, io_timeout=10,
                    ingest_per_minute=60,
                )

    def test_same_admin_and_ingest_token_rejected(self) -> None:
        same_ingestor = self.make_ingestor(ADMIN_TOKEN)
        with self.assertRaises(ValueError):
            create_server(
                "127.0.0.1", 0, engine=self.engine, store=self.store, registry=self.registry,
                llm=self.llm, ingestor=same_ingestor, admin_token=ADMIN_TOKEN,
                max_connections=32, io_timeout=10, ingest_per_minute=60,
            )

    # ---------- 本地无管理令牌的 Cookie 边界 ----------

    def test_local_cookie_grants_same_origin_api_access(self) -> None:
        server = self.launch(admin_token="")
        cookie, set_cookie = self.local_cookie(server)
        self.assertTrue(cookie.startswith(f"ops_local_{server.server_port}="))
        self.assertIn("Path=/api", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Strict", set_cookie)
        # 缺失或伪造 Cookie 均按未认证处理，合法 Cookie 可访问管理接口。
        self.assert_status(server, "GET", "/api/sessions", 401)
        forged = f"ops_local_{server.server_port}=forged-cookie-value"
        self.assert_status(server, "GET", "/api/sessions", 401, headers={"Cookie": forged})
        data = self.assert_status(server, "GET", "/api/sessions", 200, headers={"Cookie": cookie})
        self.assertEqual(data["sessions"], [])

    def test_local_cookie_rejects_cross_site_requests(self) -> None:
        server = self.launch(admin_token="")
        cookie, _ = self.local_cookie(server)
        # 跨站 Origin 在来源校验阶段被拒绝。
        self.assert_status(server, "GET", "/api/sessions", 403,
                           headers={"Cookie": cookie, "Origin": "http://evil.example"})
        # 跨站 Fetch Metadata 在凭据校验阶段被拒绝。
        self.assert_status(server, "GET", "/api/sessions", 401,
                           headers={"Cookie": cookie, "Sec-Fetch-Site": "cross-site"})

    def test_proxy_origin_matches_both_host_and_scheme(self):
        policy = AccessPolicy(ADMIN_TOKEN, "https://ops.example.org/")
        for host, origin, valid in (
            ("ops.example.org", "https://ops.example.org", True),
            ("ops.example.org", "http://ops.example.org", False),
            ("127.0.0.1:8090", "https://ops.example.org", False),
            ("127.0.0.1:8090", "http://127.0.0.1:8090", True),
        ):
            headers = Message()
            headers["Host"], headers["Origin"] = host, origin
            self.assertEqual(policy.trusted_request(headers, ("127.0.0.1", 8090)), valid)
        for origin in ("https://ops.example.org:bad", "https://name@ops.example.org", "https://a/path"):
            with self.assertRaises(ValueError):
                AccessPolicy(ADMIN_TOKEN, origin)

    def test_ingest_alerts_rejects_duplicate_status_keys(self) -> None:
        # 原始 JSON 中重复 status 键应返回 400，且整批拒绝不写文件
        single = b'{"host": "H2", "alert_type": "av", "status": "open", "status": "closed"}'
        batch = (
            b'{"alerts": ['
            b'{"host": "H1", "status": "open"}, '
            b'{"host": "H2", "alert_type": "av", "status": "open", "status": "closed"}'
            b']}'
        )
        server = self.launch()
        for case_name, payload in (("单条告警", single), ("包装批次", batch)):
            with self.subTest(case=case_name):
                status, body = self.request(
                    server,
                    "POST",
                    "/api/ingest/alerts",
                    body=payload,
                    headers={**INGEST_AUTH, "Content-Type": "application/json"},
                )
                self.assertEqual(status, 400)
                self.assertIs(body.get("ok"), False)
                self.assertEqual(self.ingest_files(), [])

    def test_chat_rejects_stale_config_version_with_409(self) -> None:
        """配置版本变化后，携带旧版本的聊天请求必须返回 409 且不创建会话或调用模型。"""
        from unittest import mock
        from agent.llm_client import LLMClient, LLMConfig

        real_llm = LLMClient(LLMConfig())
        engine = AgentEngine(real_llm, self.registry, self.store)
        server = create_server(
            "127.0.0.1", 0, engine=engine, store=self.store, registry=self.registry,
            llm=real_llm, ingestor=self.ingestor, project_root=self.root,
            admin_token=ADMIN_TOKEN, max_connections=32, io_timeout=10,
            ingest_per_minute=60,
        )
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05},
            name="test-config-version", daemon=True,
        )
        thread.start()
        self._servers[server] = thread
        self.addCleanup(self.stop_server, server)

        status, cfg_res = self.request(server, "GET", "/api/llm/config", headers=ADMIN_AUTH)
        self.assertEqual(status, 200)
        old_ver = cfg_res["config"]["config_version"]
        self.assertEqual(old_ver, real_llm.get_config_version())

        real_llm.update_config(model="Qwen3.5-9B-alt")
        with mock.patch.object(real_llm, "chat") as chat_mock:
            status, body = self.post_json(
                server,
                "/api/chat",
                {"message": "敏感运维日志", "expected_config_version": old_ver},
                auth=ADMIN_AUTH,
            )
            chat_mock.assert_not_called()
        self.assertEqual(status, 409)
        self.assertEqual(body["code"], "llm_config_changed")
        self.assertEqual(body["config"]["config_version"], old_ver + 1)
        self.assertEqual(body["config"]["model"], "Qwen3.5-9B-alt")
        self.assertEqual(self.store.list_sessions(), [])

        status, bad = self.post_json(
            server,
            "/api/chat",
            {"message": "你好", "expected_config_version": 0},
            auth=ADMIN_AUTH,
        )
        self.assertEqual(status, 400)
        self.assertFalse(bad["ok"])


if __name__ == "__main__":
    unittest.main()
