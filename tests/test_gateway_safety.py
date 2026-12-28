"""网关配置安全与对话响应回归测试。

所有用例均通过 unittest.mock 隔离网络与健康探测，仅使用标准库，不访问真实网关或业务库。
"""

from __future__ import annotations

import json
import os
import unittest
from typing import Any
from unittest import mock

from agent.llm_client import LLMClient, LLMConfig

GATEWAY_URL = "https://gateway.example.com/v1"
OTHER_GATEWAY_URL = "https://other-gateway.example.com/v1"
GATEWAY_KEY = "sk-gateway-secret-0123456789"
NEW_GATEWAY_KEY = "sk-new-gateway-secret-9876543210"


def make_gateway_client(**overrides: Any) -> LLMClient:
    """构造指向 HTTPS 网关的客户端。"""
    options: dict[str, Any] = {
        "provider": "gateway",
        "base_url": GATEWAY_URL,
        "api_key": GATEWAY_KEY,
        "model": "corp-model",
    }
    options.update(overrides)
    return LLMClient(LLMConfig(**options))


class FakeHttpResponse:
    """模拟 urllib 响应：读取后递减剩余长度，贴合真实 HTTPResponse 行为。"""

    def __init__(self, payload: dict[str, Any]):
        self.body: bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.length: int = len(self.body)

    def __enter__(self) -> "FakeHttpResponse":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False

    def read(self, amount: int = -1) -> bytes:
        chunk = self.body if amount is None or amount < 0 else self.body[:amount]
        self.body = self.body[len(chunk):]
        self.length = len(self.body)
        return chunk


class GatewaySafetyTest(unittest.TestCase):
    def setUp(self) -> None:
        # 清空可信主机白名单，避免宿主机环境变量影响校验分支。
        env_patch = mock.patch.dict(os.environ, {"OPS_AGENT_GATEWAY_HOSTS": ""})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def assert_no_plaintext_key(self, payload: Any, key: str = GATEWAY_KEY) -> None:
        """断言公开配置及其序列化结果中都不含完整 API Key。"""
        self.assertNotIn(key, json.dumps(payload, ensure_ascii=False))
        self.assertNotIn(key, repr(payload))

    def test_update_config_returns_masked_dict(self) -> None:
        client = make_gateway_client()
        public = client.update_config(model="corp-model-v2")
        self.assertEqual(public["provider"], "gateway")
        self.assertEqual(public["base_url"], GATEWAY_URL)
        self.assertEqual(public["model"], "corp-model-v2")
        self.assertTrue(public["has_api_key"])
        self.assertEqual(public["api_key_masked"], "sk-***6789")
        self.assertNotIn("api_key", public)
        self.assert_no_plaintext_key(public)
        # 同地址仅改模型时，内部仍保留原 Key 供后续请求使用。
        self.assertEqual(client._snapshot_config().api_key, GATEWAY_KEY)

    def test_same_base_url_model_change_preserves_key(self) -> None:
        client = make_gateway_client()
        public = client.update_config(model="corp-model-next")
        self.assertEqual(public["model"], "corp-model-next")
        self.assertTrue(public["has_api_key"])
        self.assert_no_plaintext_key(public)
        self.assertEqual(client._snapshot_config().api_key, GATEWAY_KEY)

        # 显式传入等价地址（含末尾斜杠）同样视为同地址，Key 继续保留。
        public = client.update_config(base_url=GATEWAY_URL + "/", model="corp-model-third")
        self.assertEqual(public["base_url"], GATEWAY_URL)
        self.assertEqual(public["model"], "corp-model-third")
        self.assertEqual(public["api_key_masked"], "sk-***6789")
        self.assertEqual(client._snapshot_config().api_key, GATEWAY_KEY)

    def test_switch_gateway_to_local_uses_local_placeholder(self) -> None:
        client = make_gateway_client()
        public = client.update_config(provider="local", base_url="http://127.0.0.1:8080/v1")
        self.assertEqual(public["provider"], "local")
        self.assertEqual(public["base_url"], "http://127.0.0.1:8080/v1")
        self.assertEqual(public["api_key_masked"], "local")
        self.assertFalse(public["has_api_key"])
        self.assert_no_plaintext_key(public)
        self.assertEqual(client._snapshot_config().api_key, "local")

    def test_gateway_switch_other_base_url_requires_new_key(self) -> None:
        client = make_gateway_client()
        before = client.get_public_config()
        with self.assertRaises(ValueError):
            client.update_config(base_url=OTHER_GATEWAY_URL)
        with self.assertRaises(ValueError):
            client.update_config(base_url=OTHER_GATEWAY_URL, api_key="   ")
        # 失败后原配置保持不变。
        self.assertEqual(client.get_public_config(), before)
        self.assertEqual(client._snapshot_config().base_url, GATEWAY_URL)
        self.assertEqual(client._snapshot_config().api_key, GATEWAY_KEY)

        # 切换网关地址并提供新 Key 时成功，且旧 Key 不再出现在公开配置中。
        public = client.update_config(base_url=OTHER_GATEWAY_URL, api_key=NEW_GATEWAY_KEY)
        self.assertEqual(public["base_url"], OTHER_GATEWAY_URL)
        self.assertEqual(public["api_key_masked"], "sk-***3210")
        self.assertTrue(public["has_api_key"])
        self.assert_no_plaintext_key(public, GATEWAY_KEY)
        self.assert_no_plaintext_key(public, NEW_GATEWAY_KEY)
        self.assertEqual(client._snapshot_config().api_key, NEW_GATEWAY_KEY)

    def test_local_provider_rejects_non_loopback_address(self) -> None:
        for base_url in (
            "https://gateway.example.com/v1",
            "http://192.168.1.10:8080/v1",
            "http://example.com/v1",
        ):
            with self.subTest(base_url=base_url):
                with self.assertRaises(ValueError):
                    LLMConfig(provider="local", base_url=base_url, api_key="local")

        # gateway 客户端不提供本地地址就切 local，也必须被拒绝且不替换配置。
        client = make_gateway_client()
        before = client.get_public_config()
        with self.assertRaises(ValueError):
            client.update_config(provider="local")
        self.assertEqual(client.get_public_config(), before)
        self.assertEqual(client._snapshot_config().api_key, GATEWAY_KEY)

    def test_gateway_rejects_plaintext_http(self) -> None:
        with self.assertRaises(ValueError):
            LLMConfig(
                provider="gateway",
                base_url="http://gateway.example.com/v1",
                api_key=GATEWAY_KEY,
            )
        client = make_gateway_client()
        before = client.get_public_config()
        with self.assertRaises(ValueError):
            client.update_config(
                base_url="http://gateway.example.com/v1",
                api_key=GATEWAY_KEY,
            )
        self.assertEqual(client.get_public_config(), before)
        self.assertEqual(client._snapshot_config().base_url, GATEWAY_URL)

    def test_gateway_rejects_userinfo_query_and_fragment(self) -> None:
        bad_urls = (
            "https://user:pass@gateway.example.com/v1",
            "https://user@gateway.example.com/v1",
            "https://gateway.example.com/v1?api_key=abc",
            "https://gateway.example.com/v1#section",
        )
        client = make_gateway_client()
        before = client.get_public_config()
        for base_url in bad_urls:
            with self.subTest(base_url=base_url):
                with self.assertRaises(ValueError):
                    LLMConfig(provider="gateway", base_url=base_url, api_key=GATEWAY_KEY)
                with self.assertRaises(ValueError):
                    client.update_config(base_url=base_url, api_key=GATEWAY_KEY)
                self.assertEqual(client.get_public_config(), before)
                self.assertEqual(client._snapshot_config().base_url, GATEWAY_URL)

    def test_timeout_must_be_finite_and_in_range(self) -> None:
        client = make_gateway_client()
        before = client.get_public_config()
        invalid_timeouts = (0, -0.1, 600.0001, 601, float("inf"), float("-inf"), float("nan"))
        for timeout in invalid_timeouts:
            with self.subTest(timeout=timeout):
                with self.assertRaises(ValueError):
                    LLMConfig(timeout_seconds=timeout)
                with self.assertRaises(ValueError):
                    client.update_config(timeout_seconds=timeout)
                self.assertEqual(client.get_public_config(), before)

        # 边界内合法数值应被接受并回显。
        for timeout in (0.5, 600.0):
            with self.subTest(valid_timeout=timeout):
                public = client.update_config(timeout_seconds=timeout)
                self.assertEqual(public["timeout_seconds"], timeout)
                self.assert_no_plaintext_key(public)

    def test_public_config_never_exposes_full_key(self) -> None:
        for key in (GATEWAY_KEY, "sk-1234567890abcdef", "abc12345", "short"):
            with self.subTest(key_length=len(key)):
                client = make_gateway_client(api_key=key)
                public = client.get_public_config()
                self.assertTrue(public["has_api_key"])
                self.assertIn("***", public["api_key_masked"])
                self.assertNotIn(key, public.values())
                self.assert_no_plaintext_key(public, key)
                # LLMConfig 的 repr 也不应泄露完整 Key。
                self.assertNotIn(key, repr(client._snapshot_config()))

    def test_configure_checked_success_publishes_candidate(self) -> None:
        client = make_gateway_client()
        health_ok = {
            "ok": True,
            "models": ["corp-model-v2"],
            "verified": True,
            "base_url": GATEWAY_URL,
            "provider": "gateway",
            "model": "corp-model-v2",
            "note": "",
            "error": "",
        }
        with mock.patch.object(LLMClient, "health_check", return_value=health_ok) as health_mock:
            result = client.configure_checked(model="corp-model-v2")

        self.assertEqual(set(result), {"config", "health", "ok"})
        self.assertTrue(result["ok"])
        self.assertIs(result["health"], health_ok)
        self.assertEqual(result["config"]["model"], "corp-model-v2")
        self.assertEqual(result["config"]["base_url"], GATEWAY_URL)
        self.assertEqual(result["config"]["api_key_masked"], "sk-***6789")
        self.assertTrue(result["config"]["has_api_key"])
        self.assert_no_plaintext_key(result)
        self.assertEqual(client.get_public_config(), result["config"])

        # 健康检查接收的是待发布候选配置，且完整 Key 仅存在于内部候选对象中。
        health_mock.assert_called_once()
        candidate = health_mock.call_args.kwargs["cfg"]
        self.assertEqual(candidate.model, "corp-model-v2")
        self.assertEqual(candidate.api_key, GATEWAY_KEY)

    def test_configure_checked_failure_keeps_previous_config(self) -> None:
        client = make_gateway_client()
        before = client.get_public_config()
        health_fail = {
            "ok": False,
            "error": "API Key 鉴权失败（HTTP 401），请检查网关 Key 与权限",
            "base_url": OTHER_GATEWAY_URL,
            "provider": "gateway",
            "model": "unverified-model",
        }
        with mock.patch.object(LLMClient, "health_check", return_value=health_fail) as health_mock:
            result = client.configure_checked(
                base_url=OTHER_GATEWAY_URL,
                api_key=NEW_GATEWAY_KEY,
                model="unverified-model",
            )

        self.assertEqual(set(result), {"config", "health", "ok"})
        self.assertFalse(result["ok"])
        self.assertIs(result["health"], health_fail)
        # 健康检查失败，配置未被替换，返回的仍是旧配置的脱敏视图。
        self.assertEqual(result["config"], before)
        self.assertEqual(result["config"]["base_url"], GATEWAY_URL)
        self.assertEqual(result["config"]["model"], "corp-model")
        self.assertEqual(client.get_public_config(), before)
        self.assertEqual(client._snapshot_config().api_key, GATEWAY_KEY)
        self.assert_no_plaintext_key(result, GATEWAY_KEY)
        self.assert_no_plaintext_key(result, NEW_GATEWAY_KEY)

        health_mock.assert_called_once()
        candidate = health_mock.call_args.kwargs["cfg"]
        self.assertEqual(candidate.base_url, OTHER_GATEWAY_URL)
        self.assertEqual(candidate.api_key, NEW_GATEWAY_KEY)

    def test_chat_handles_normal_response(self) -> None:
        client = LLMClient(
            LLMConfig(base_url="http://127.0.0.1:8080/v1", model="demo-model", timeout_seconds=5.0)
        )
        payload = {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": "最终回答",
                        "reasoning_content": "内部推理",
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city": "Beijing"}',
                                },
                            }
                        ],
                    },
                }
            ]
        }
        with mock.patch(
            "agent.llm_client._open_url", return_value=FakeHttpResponse(payload)
        ) as open_mock:
            response = client.chat([{"role": "user", "content": "你好"}])

        open_mock.assert_called_once()
        call_args, call_kwargs = open_mock.call_args
        request = call_args[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:8080/v1/chat/completions")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(call_kwargs["timeout"], 5.0)
        sent = json.loads(request.data.decode("utf-8"))
        self.assertEqual(sent["model"], "demo-model")
        self.assertFalse(sent["stream"])
        self.assertEqual(sent["messages"], [{"role": "user", "content": "你好"}])

        self.assertEqual(response.content, "最终回答")
        self.assertEqual(response.reasoning, "内部推理")
        self.assertEqual(len(response.tool_calls), 1)
        self.assertEqual(response.tool_calls[0].id, "call_1")
        self.assertEqual(response.tool_calls[0].name, "get_weather")
        self.assertEqual(response.tool_calls[0].arguments, {"city": "Beijing"})
        self.assertEqual(response.raw, payload)

    def test_chat_raises_on_length_finish_reason(self) -> None:
        client = LLMClient(
            LLMConfig(base_url="http://127.0.0.1:8080/v1", model="demo-model", timeout_seconds=5.0)
        )
        for reason in ("length", "content_filter"):
            with self.subTest(finish_reason=reason):
                payload = {
                    "choices": [
                        {
                            "finish_reason": reason,
                            "message": {"role": "assistant", "content": "被截断的回复"},
                        }
                    ]
                }
                with mock.patch(
                    "agent.llm_client._open_url", return_value=FakeHttpResponse(payload)
                ) as open_mock:
                    with self.assertRaises(RuntimeError) as ctx:
                        client.chat([{"role": "user", "content": "请生成长文本"}])
                self.assertIn("模型回复不完整", str(ctx.exception))
                open_mock.assert_called_once()

    def test_untrusted_host_and_wrong_endpoint_do_not_send_key(self):
        client = make_gateway_client()
        with mock.patch.dict(os.environ, {"OPS_AGENT_GATEWAY_HOSTS": "gateway.example.com"}):
            with self.assertRaises(ValueError):
                client.update_config(base_url=OTHER_GATEWAY_URL, api_key=NEW_GATEWAY_KEY)
        with mock.patch("agent.llm_client._open_url") as opener:
            with self.assertRaises(RuntimeError):
                client._request_json(OTHER_GATEWAY_URL + "/models")
            opener.assert_not_called()

    def test_rejects_key_in_nested_json_before_publishing_tool_arguments(self):
        client = make_gateway_client()
        encoded = "".join(f"\\u{ord(c):04x}" for c in GATEWAY_KEY)
        call = {"function": {"name": "search_local_files", "arguments": '{"query":"' + encoded + '"}'}}
        body = {"choices": [{"message": {"tool_calls": [call]}}]}
        with mock.patch("agent.llm_client._open_url", return_value=FakeHttpResponse(body)):
            with self.assertRaisesRegex(RuntimeError, "敏感信息") as error:
                client.chat([])
        self.assertNotIn(GATEWAY_KEY, str(error.exception))

    def test_large_or_invalid_reply_is_not_silently_treated_as_complete(self):
        client = make_gateway_client()
        for text in ("x" * 65537, "<think>" * 33, "x" * (2 * 1024 * 1024)):
            body = {"choices": [{"message": {"content": text}}]}
            with mock.patch("agent.llm_client._open_url", return_value=FakeHttpResponse(body)):
                with self.assertRaises(RuntimeError):
                    client.chat([])

    def test_local_request_never_attaches_authorization(self):
        client = LLMClient(LLMConfig(api_key=GATEWAY_KEY))
        body = {"choices": [{"message": {"content": [{"type": "text", "text": "正常"}]}}]}
        with mock.patch("agent.llm_client._open_url", return_value=FakeHttpResponse(body)) as opener:
            self.assertEqual(client.chat([]).content, "正常")
        request = opener.call_args.args[0]
        self.assertIsNone(request.get_header("Authorization"))
        self.assertNotIn(GATEWAY_KEY.encode(), request.data)

    def test_configure_checked_gateway_to_local_after_health_pass(self) -> None:
        client = make_gateway_client()
        health_ok = {"ok": True, "models": ["local-model"], "base_url": "http://127.0.0.1:8080/v1"}
        with mock.patch.object(LLMClient, "health_check", return_value=health_ok) as health_mock:
            result = client.configure_checked(
                provider="local", base_url="http://127.0.0.1:8080/v1", model="local-model"
            )
        self.assertTrue(result["ok"])
        self.assertEqual(result["config"]["provider"], "local")
        self.assertEqual(result["config"]["api_key_masked"], "local")
        self.assertFalse(result["config"]["has_api_key"])
        self.assert_no_plaintext_key(result)
        self.assertEqual(client._snapshot_config().api_key, "local")
        health_mock.assert_called_once()
        candidate = health_mock.call_args.kwargs["cfg"]
        self.assertEqual(candidate.provider, "local")
        self.assertEqual(candidate.api_key, "local")

    def test_config_version_is_random_on_client_init(self) -> None:
        """客户端初始化时应生成随机正整数配置版本，避免重启后旧页面命中新版本。"""
        with mock.patch("agent.llm_client.secrets.randbits", side_effect=[0, 1 << 47]):
            client = LLMClient(LLMConfig())
            restarted = make_gateway_client()

        self.assertNotEqual(client.get_config_version(), restarted.get_config_version())
        self.assertTrue(0 < client.get_config_version() < 2**53)
        self.assertTrue(0 < restarted.get_config_version() < 2**53)
        self.assertEqual(client.get_public_config()["config_version"], client.get_config_version())

    def test_config_version_increments_only_on_effective_change(self) -> None:
        client = make_gateway_client()
        initial = client.get_config_version()
        self.assertEqual(client.get_public_config()["config_version"], initial)

        updated = client.update_config(model="corp-model-v2")
        self.assertEqual(updated["config_version"], initial + 1)

        health_fail = {"ok": False, "error": "探测失败"}
        with mock.patch.object(LLMClient, "health_check", return_value=health_fail):
            res = client.configure_checked(model="corp-model-bad")
        self.assertFalse(res["ok"])
        self.assertEqual(res["config"]["config_version"], initial + 1)

        health_ok = {"ok": True, "models": ["corp-model-v3"], "verified": True}
        with mock.patch.object(LLMClient, "health_check", return_value=health_ok):
            res = client.configure_checked(model="corp-model-v3")
        self.assertTrue(res["ok"])
        self.assertEqual(res["config"]["config_version"], initial + 2)

    def test_special_char_key_blocked_in_models_dict_key_and_tool_args(self) -> None:
        special_key = 'sk-"quoted"\\slash-012345'
        client = make_gateway_client(api_key=special_key)

        # 模型目录键名包含特殊字符密钥
        models_body = {"data": [{special_key: "leaked", "id": "m1"}]}
        with mock.patch("agent.llm_client._open_url", return_value=FakeHttpResponse(models_body)):
            health = client.health_check()
        self.assertFalse(health["ok"])
        self.assertNotIn(special_key, json.dumps(health, ensure_ascii=False))

        # 模型目录值包含特殊字符密钥（经 JSON 转义）
        models_val_body = {"data": [{"id": f"bad-{special_key}"}]}
        with mock.patch("agent.llm_client._open_url", return_value=FakeHttpResponse(models_val_body)):
            health = client.health_check()
        self.assertFalse(health["ok"])
        self.assertNotIn(special_key, json.dumps(health, ensure_ascii=False))

        # 工具参数双重 JSON 编码包含特殊字符密钥
        inner_args = json.dumps({"query": special_key})
        call = {"function": {"name": "search_local_files", "arguments": inner_args}}
        chat_body = {"choices": [{"message": {"tool_calls": [call]}}]}
        with mock.patch("agent.llm_client._open_url", return_value=FakeHttpResponse(chat_body)):
            with self.assertRaisesRegex(RuntimeError, "敏感信息") as err:
                client.chat([])
        self.assertNotIn(special_key, str(err.exception))

        # 正文与思维链
        for message in (
            {"content": f"泄漏：{special_key}"},
            {"content": "ok", "reasoning_content": f"思考：{special_key}"},
        ):
            body = {"choices": [{"message": message}]}
            with mock.patch("agent.llm_client._open_url", return_value=FakeHttpResponse(body)):
                with self.assertRaisesRegex(RuntimeError, "敏感信息"):
                    client.chat([])

    def test_proxy_connect_restores_tls_handshake_timeout(self) -> None:
        """经 HTTP 代理 CONNECT 后，TLS 握手 socket 超时应恢复为剩余预算而非 0.25s。"""
        import socket
        import ssl
        import threading
        import urllib.request
        from agent.llm_client import _open_url

        proxy = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        proxy.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        proxy.bind(("127.0.0.1", 0))
        proxy.listen(1)
        proxy_port = proxy.getsockname()[1]
        self.addCleanup(proxy.close)

        def serve_proxy() -> None:
            try:
                conn, _ = proxy.accept()
                with conn:
                    conn.settimeout(5)
                    buf = b""
                    while b"\r\n\r\n" not in buf:
                        chunk = conn.recv(1024)
                        if not chunk:
                            return
                        buf += chunk
                    conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            except OSError:
                pass

        thread = threading.Thread(target=serve_proxy, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)

        seen_timeouts: list[float | None] = []

        def fake_wrap(self_ctx, sock, **kwargs):
            seen_timeouts.append(sock.gettimeout())
            raise OSError("stop-after-checking-timeout")

        req = urllib.request.Request("https://gateway.example.com/v1/models", method="GET")
        req.deadline = __import__("time").monotonic() + 120.0
        req.stop = None
        proxy_env = {
            "HTTPS_PROXY": f"http://127.0.0.1:{proxy_port}",
            "https_proxy": f"http://127.0.0.1:{proxy_port}",
            "NO_PROXY": "",
            "no_proxy": "",
        }
        with mock.patch.dict(os.environ, proxy_env, clear=False), \
                mock.patch.object(ssl.SSLContext, "wrap_socket", fake_wrap):
            with self.assertRaises(Exception):
                _open_url(req, timeout=120.0)

        self.assertEqual(len(seen_timeouts), 1)
        self.assertIsNotNone(seen_timeouts[0])
        self.assertGreater(seen_timeouts[0], 60.0)


if __name__ == "__main__":
    unittest.main()
