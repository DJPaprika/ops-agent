"""Web 层单元测试：路由、会话接口与 SSE 帧（使用模拟 LLM，不触网）。"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import MagicMock

from agent.engine import AgentEngine
from agent.llm_client import LLMClient, LLMResponse, ToolCall
from agent.storage import SessionStore
from agent.tools import ToolSpec, ToolRegistry
from web.server import create_server

ADMIN = "test-ops-admin-token-0123456789"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class FakeLLM:
    """可控的假 LLM：第一次返回工具调用，第二次返回最终答案。"""

    def __init__(self) -> None:
        self.calls = 0

    def health_check(self) -> dict:
        return {"ok": True, "models": ["fake-model"], "base_url": "http://fake/v1"}

    def chat(self, messages, tools=None) -> LLMResponse:
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(
                content="",
                reasoning="先读取日志尾部。",
                tool_calls=[
                    ToolCall(id="call_sse_1", name="read_log_tail", arguments={"file_path": "a.log"})
                ],
                raw={},
            )
        return LLMResponse(content="## 结论\n\n一切正常。", reasoning="", tool_calls=[], raw={})


def build_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="read_log_tail",
            description="读取日志尾部",
            parameters={
                "type": "object",
                "properties": {"file_path": {"type": "string"}},
                "required": ["file_path"],
            },
            handler=lambda args: {
                "file": args.get("file_path", ""),
                "total_lines": 2,
                "returned_lines": 2,
                "content": ["ok", "done"],
            },
        )
    )
    return registry


class ServerTestCase(unittest.TestCase):
    """在后台线程启动真实 HTTP 服务，绑定 0 号端口。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.store = SessionStore(Path(cls._tmp.name) / "web.db")
        cls.registry = build_registry()
        cls.llm = FakeLLM()
        cls.engine = AgentEngine(llm=cls.llm, registry=cls.registry, store=cls.store, max_steps=3)
        cls.server = create_server(
            "127.0.0.1",
            0,
            admin_token=ADMIN,
            engine=cls.engine,
            store=cls.store,
            registry=cls.registry,
            llm=cls.llm,
        )
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.store.close()
        cls._tmp.cleanup()

    # ---------- HTTP 辅助 ----------

    def setUp(self) -> None:
        # 每个用例重置假 LLM 的调用计数，保证“先工具后答案”的脚本稳定。
        self.llm.calls = 0

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def request(self, path: str, method: str = "GET", payload: dict | None = None):
        data = None
        headers = {"Authorization": f"Bearer {ADMIN}"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.url(path), data=data, headers=headers, method=method)
        return OPENER.open(request, timeout=10)

    def read_json(self, response) -> dict:
        with response:
            return json.loads(response.read().decode("utf-8"))

    # ---------- 用例 ----------

    def test_get_index_serves_html(self) -> None:
        with self.request("/") as response:
            self.assertEqual(response.status, 200)
            self.assertIn("text/html", response.headers["Content-Type"])
            body = response.read().decode("utf-8")
        self.assertIn("OpsAgent", body)
        self.assertIn("/static/app.js", body)

    def test_static_assets_and_traversal(self) -> None:
        with self.request("/static/style.css") as response:
            self.assertEqual(response.status, 200)
            self.assertIn("text/css", response.headers["Content-Type"])
            self.assertIn("--bg-base", response.read().decode("utf-8"))

        with self.request("/static/app.js") as response:
            self.assertEqual(response.status, 200)
            self.assertIn("javascript", response.headers["Content-Type"])

        for bad in ("/static/../server.py", "/static/%2e%2e/server.py", "/static/secret.txt"):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.request(bad)
            ctx.exception.close()
            self.assertEqual(ctx.exception.code, 404)

    def test_health_endpoint(self) -> None:
        data = self.read_json(self.request("/api/health"))
        self.assertTrue(data["ok"])
        self.assertEqual(data["server"], "ops-agent")
        self.assertTrue(data["llm"]["ok"])

    def test_tools_endpoint(self) -> None:
        data = self.read_json(self.request("/api/tools"))
        self.assertEqual(len(data["tools"]), 1)
        self.assertEqual(data["tools"][0]["name"], "read_log_tail")

    def test_create_list_get_delete_session(self) -> None:
        with self.request("/api/sessions", method="POST", payload={"title": "接口测试会话"}) as response:
            self.assertEqual(response.status, 201)
            created = json.loads(response.read().decode("utf-8"))
        self.assertEqual(created["title"], "接口测试会话")

        listing = self.read_json(self.request("/api/sessions"))
        self.assertTrue(any(item["id"] == created["id"] for item in listing["sessions"]))

        detail = self.read_json(self.request(f"/api/sessions/{created['id']}"))
        self.assertEqual(detail["id"], created["id"])
        self.assertEqual(detail["messages"], [])
        self.assertEqual(detail["tool_runs"], [])

        with self.request(f"/api/sessions/{created['id']}", method="DELETE") as response:
            self.assertEqual(response.status, 200)
            self.assertTrue(json.loads(response.read().decode("utf-8"))["ok"])

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.request(f"/api/sessions/{created['id']}")
        ctx.exception.close()
        self.assertEqual(ctx.exception.code, 404)

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.request(f"/api/sessions/{created['id']}", method="DELETE")
        ctx.exception.close()
        self.assertEqual(ctx.exception.code, 404)

    def test_chat_streams_sse_frames(self) -> None:
        session = self.store.create_session("SSE 会话")
        request = urllib.request.Request(
            self.url("/api/chat"),
            data=json.dumps({"session_id": session["id"], "message": "请分析日志"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {ADMIN}"},
            method="POST",
        )
        with OPENER.open(request, timeout=15) as response:
            self.assertEqual(response.status, 200)
            self.assertIn("text/event-stream", response.headers["Content-Type"])
            self.assertEqual(response.headers["Cache-Control"], "no-cache")
            self.assertEqual(response.headers["X-Accel-Buffering"], "no")
            raw = response.read().decode("utf-8")

        frames = [line[len("data:"):].strip() for line in raw.splitlines() if line.startswith("data:")]
        self.assertTrue(frames, "SSE 响应中没有任何 data: 帧")
        events = [json.loads(frame) for frame in frames]
        types = [event["type"] for event in events]

        self.assertEqual(types[0], "session")
        self.assertEqual(events[0]["session_id"], session["id"])
        self.assertIn("thought", types)
        self.assertIn("tool_call", types)
        self.assertIn("tool_result", types)
        self.assertIn("answer", types)
        self.assertEqual(types[-1], "done")

        tool_call = next(event for event in events if event["type"] == "tool_call")
        self.assertEqual(tool_call["name"], "read_log_tail")
        answer = next(event for event in events if event["type"] == "answer")
        self.assertIn("一切正常", answer["content"])

        stored = self.store.get_session(session["id"])
        self.assertEqual([message["role"] for message in stored["messages"]], ["user", "assistant"])
        self.assertEqual(len(stored["tool_runs"]), 1)

    def test_chat_auto_creates_session_when_missing(self) -> None:
        request = urllib.request.Request(
            self.url("/api/chat"),
            data=json.dumps({"message": "自动建会话"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {ADMIN}"},
            method="POST",
        )
        with OPENER.open(request, timeout=15) as response:
            raw = response.read().decode("utf-8")
        frames = [line[len("data:"):].strip() for line in raw.splitlines() if line.startswith("data:")]
        first = json.loads(frames[0])
        self.assertEqual(first["type"], "session")
        self.assertTrue(first["session_id"])
        self.assertIsNotNone(self.store.get_session(first["session_id"]))

    def test_chat_unknown_session_returns_404(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.request(
                "/api/chat",
                method="POST",
                payload={"session_id": "does-not-exist", "message": "你好"},
            )
        ctx.exception.close()
        self.assertEqual(ctx.exception.code, 404)

    def test_chat_empty_message_returns_400(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.request("/api/chat", method="POST", payload={"message": "   "})
        ctx.exception.close()
        self.assertEqual(ctx.exception.code, 400)

    def test_unknown_route_returns_404(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.request("/api/unknown")
        ctx.exception.close()
        self.assertEqual(ctx.exception.code, 404)


class ChatErrorEventTest(unittest.TestCase):
    """引擎抛异常时，SSE 应输出 error 帧而不是挂起连接。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = SessionStore(Path(self._tmp.name) / "err.db")
        self.registry = build_registry()
        self.llm = MagicMock(spec=LLMClient)
        self.llm.health_check.return_value = {"ok": False, "error": "未启动"}
        self.engine = MagicMock()
        self.engine.run_turn.side_effect = RuntimeError("模型连接失败")
        self.server = create_server(
            "127.0.0.1",
            0,
            admin_token=ADMIN,
            engine=self.engine,
            store=self.store,
            registry=self.registry,
            llm=self.llm,
        )
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.store.close()

    def test_error_event_is_emitted(self) -> None:
        session = self.store.create_session("错误会话")
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/chat",
            data=json.dumps({"session_id": session["id"], "message": "触发错误"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {ADMIN}"},
            method="POST",
        )
        with OPENER.open(request, timeout=15) as response:
            raw = response.read().decode("utf-8")
        frames = [line[len("data:"):].strip() for line in raw.splitlines() if line.startswith("data:")]
        events = [json.loads(frame) for frame in frames]
        self.assertEqual(events[0]["type"], "session")
        self.assertEqual(events[-1]["type"], "error")
        self.assertIn("模型连接失败", events[-1]["message"])


if __name__ == "__main__":
    unittest.main()
