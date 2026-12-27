"""真实环回连接下的 SSE 断开、模型读超时与服务器资源释放测试。"""

from __future__ import annotations

import http.client
import json
import threading
import unittest
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agent import AgentEngine, LLMClient, LLMConfig, SessionStore
from agent.tools import ToolRegistry
from web import create_server


class ModelStub(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.server.requests += 1
        if self.server.partial_body:
            self.send_response(200)
            self.send_header("Content-Length", "3000")
            self.end_headers()
            self.wfile.write(b'{"choices":[')
            self.wfile.flush()
        self.server.waiting.set()
        self.server.release.wait(8)


class StreamTransportTest(unittest.TestCase):
    def setUp(self):
        self.model = ThreadingHTTPServer(("127.0.0.1", 0), ModelStub)
        self.model.partial_body = False
        self.model.waiting = threading.Event()
        self.model.release = threading.Event()
        self.model.requests = 0
        self.store = SessionStore(":memory:")
        self.addCleanup(self.store.close)
        self.serve(self.model)
        self.addCleanup(self.model.release.set)
        self.client = LLMClient(LLMConfig(
            base_url=f"http://127.0.0.1:{self.model.server_port}/v1", timeout_seconds=7,
        ))
        self.sid = self.store.create_session()["id"]
        registry = ToolRegistry()
        self.web = create_server(
            "127.0.0.1", 0, AgentEngine(self.client, registry, self.store),
            self.store, registry, self.client, admin_token="test-stream-administrator-012345",
        )
        self.serve(self.web)

    def serve(self, server):
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def connect(self):
        client = http.client.HTTPConnection("127.0.0.1", self.web.server_port, timeout=3)
        self.addCleanup(client.close)
        client.request("POST", "/api/chat", json.dumps({"session_id": self.sid, "message": "test"}),
                       {"Content-Type": "application/json", "Authorization": "Bearer test-stream-administrator-012345"})
        response = client.getresponse()
        self.addCleanup(response.close)
        self.assertEqual(response.status, 200)
        self.assertIn(b"session", response.readline())
        self.assertTrue(self.model.waiting.wait(2))
        return client, response

    def assert_released(self):
        with self.web._active:
            self.assertTrue(self.web._active.wait_for(lambda: not self.web._sockets, timeout=3))
        self.assertFalse(self.model.release.is_set())
        self.assertEqual(self.model.requests, 1)
        session = self.store.get_session(self.sid)
        self.assertEqual(session["messages"][-1]["turn_status"], "cancelled")
        self.assertFalse(session["tool_runs"])

    def test_disconnect_while_waiting_for_response_headers(self):
        client, response = self.connect()
        response.close()
        client.close()
        self.assert_released()

    def test_disconnect_with_incomplete_response_body(self):
        self.model.partial_body = True
        client, response = self.connect()
        response.close()
        client.close()
        self.assert_released()

    def test_draining_server_emits_cancelled_frame(self):
        _, response = self.connect()
        self.assertTrue(self.web.drain(timeout=3))
        self.assertIn(b'"cancelled"', response.read())
        self.assert_released()

    def test_connection_limit_is_enforced_before_starting_another_handler(self):
        registry = ToolRegistry()
        small = create_server("127.0.0.1", 0, self.web.engine, self.store, registry, self.client,
                              max_connections=1, io_timeout=2)
        self.addCleanup(self.assertFalse, small._rejected)
        self.serve(small)
        with closing(http.client.HTTPConnection("127.0.0.1", small.server_port, timeout=2)) as first:
            first.connect()
            first.send(b"GET /api/live HTTP/1.1\r\n")
            for _ in range(3):
                with closing(http.client.HTTPConnection("127.0.0.1", small.server_port, timeout=2)) as other:
                    other.request("GET", "/api/live")
                    with other.getresponse() as response:
                        self.assertEqual(response.status, 503)
                        self.assertEqual(response.read(), b"")
            first.send(f"Host: 127.0.0.1:{small.server_port}\r\n\r\n".encode())
            with http.client.HTTPResponse(first.sock) as response:
                response.begin()
                self.assertEqual(response.status, 200)
                response.read()


if __name__ == "__main__":
    unittest.main()
