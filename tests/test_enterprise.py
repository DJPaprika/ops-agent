"""企业级扩展能力测试：多模型/公司网关热切换 与 EDR 告警 Webhook 接入。

全程仅使用标准库 unittest + unittest.mock + tempfile，不依赖真实网络或本地 LLM。
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from agent import AgentEngine, AlertIngestor, IngestConfig, LLMClient, LLMConfig, SessionStore
from agent.tools import build_default_registry
from web import create_server

ADMIN = "test-ops-admin-token-0123456789"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class LLMClientConfigTest(unittest.TestCase):
    def test_mask_api_key_variants(self) -> None:
        self.assertEqual(LLMClient.mask_api_key(""), "")
        self.assertEqual(LLMClient.mask_api_key("local"), "local")
        self.assertEqual(LLMClient.mask_api_key("short"), "***")
        self.assertEqual(LLMClient.mask_api_key("sk-test-1234567890"), "sk-***7890")

    def test_update_config_switch_and_preserve_key(self) -> None:
        client = LLMClient(LLMConfig())
        pub = client.get_public_config()
        self.assertEqual(pub["provider"], "local")
        self.assertFalse(pub["has_api_key"])
        self.assertNotIn("api_key", pub)

        updated = client.update_config(
            provider="gateway",
            base_url="https://gateway.example.com/v1",
            api_key="sk-test-1234567890",
            model="deepseek-chat",
            temperature=0.3,
            timeout_seconds=90,
        )
        self.assertEqual(updated["provider"], "gateway")
        self.assertTrue(updated["has_api_key"])
        self.assertEqual(updated["api_key_masked"], "sk-***7890")
        self.assertNotIn("api_key", updated)

        # 留空 api_key 时应保留原 Key
        updated_again = client.update_config(model="qwen-plus", api_key="")
        self.assertEqual(updated_again["model"], "qwen-plus")
        self.assertEqual(updated_again["api_key_masked"], "sk-***7890")
        self.assertEqual(client.config.api_key, "sk-test-1234567890")

    def test_update_config_validation_errors(self) -> None:
        client = LLMClient(LLMConfig())
        with self.assertRaises(ValueError):
            client.update_config(provider="invalid")
        with self.assertRaises(ValueError):
            client.update_config(base_url="ftp://example.com")
        with self.assertRaises(ValueError):
            client.update_config(model="   ")
        with self.assertRaises(ValueError):
            client.update_config(temperature=2.5)
        with self.assertRaises(ValueError):
            client.update_config(timeout_seconds=0)

    def test_gateway_health_check_404_and_401(self) -> None:
        client = LLMClient(
            LLMConfig(
                provider="gateway",
                base_url="https://gateway.example.com/v1",
                api_key="sk-test-1234567890",
                model="corp-model",
            )
        )
        err_404 = RuntimeError("HTTP 404")
        err_404.status_code = 404  # type: ignore[attr-defined]
        with mock.patch.object(client, "_request_json", side_effect=err_404):
            res = client.health_check()
        self.assertTrue(res["ok"])
        self.assertEqual(res["models"], ["corp-model"])
        self.assertEqual(res["provider"], "gateway")

        err_401 = RuntimeError("HTTP 401")
        err_401.status_code = 401  # type: ignore[attr-defined]
        with mock.patch.object(client, "_request_json", side_effect=err_401):
            res = client.health_check()
        self.assertFalse(res["ok"])
        self.assertIn("鉴权", res["error"])


class AlertIngestorTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.target_dir = self.root / "logs" / "ingested"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_verify_token_statuses(self) -> None:
        disabled = AlertIngestor(IngestConfig(enabled=False, token="tok-test-secret", target_dir=self.target_dir))
        self.assertEqual(disabled.verify_token("Bearer tok-test-secret", None)[0], 503)

        no_token = AlertIngestor(IngestConfig(enabled=True, token="", target_dir=self.target_dir))
        self.assertEqual(no_token.verify_token("Bearer anything", None)[0], 403)

        ingestor = AlertIngestor(IngestConfig(enabled=True, token="tok-test-secret", target_dir=self.target_dir))
        self.assertEqual(ingestor.verify_token(None, None)[0], 401)
        self.assertEqual(ingestor.verify_token("Bearer wrong", None)[0], 401)
        self.assertEqual(ingestor.verify_token("Bearer tok-test-secret", None)[0], 200)
        self.assertEqual(ingestor.verify_token(None, "tok-test-secret")[0], 200)

    def test_sanitize_source_prevents_traversal(self) -> None:
        self.assertEqual(AlertIngestor.sanitize_source("../../evil/test"), "evil_test")
        self.assertEqual(AlertIngestor.sanitize_source("///...///"), "edr")
        self.assertEqual(len(AlertIngestor.sanitize_source("a" * 80)), 40)

    def test_extract_and_ingest_variants(self) -> None:
        ingestor = AlertIngestor(
            IngestConfig(token="tok-test-secret", target_dir=self.target_dir, max_batch_size=2)
        )
        # 1. 包装字典
        r1 = ingestor.ingest(
            {"source": "tianqing", "alerts": [{"host": "PC01", "alert_type": "违规外联", "status": "未闭环"}]},
            project_root=self.root,
        )
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["accepted"], 1)
        self.assertTrue(r1["file_path"].startswith("logs/ingested/tianqing_"))

        # 2. 裸数组
        r2 = ingestor.ingest([{"host": "PC02", "severity": "高"}], source_override="asiainfo", project_root=self.root)
        self.assertEqual(r2["accepted"], 1)

        # 3. 单条告警对象
        r3 = ingestor.ingest({"主机": "PC03", "告警类型": "病毒木马查杀"}, source_override="single", project_root=self.root)
        self.assertEqual(r3["accepted"], 1)

        # 4. 非法单对象与超批量
        with self.assertRaises(ValueError):
            ingestor.extract_alerts({"foo": "bar"})
        with self.assertRaises(ValueError):
            ingestor.extract_alerts([{"host": "A"}, {"host": "B"}, {"host": "C"}])

        files = ingestor.list_files(project_root=self.root)
        self.assertEqual(len(files), 3)
        self.assertTrue(all(item["line_count"] == 1 for item in files))


class EnterpriseServerIntegrationTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.target_dir = self.root / "logs" / "ingested"
        self.db_path = self.root / "logs" / "test.db"

        self.store = SessionStore(self.db_path)
        self.llm = LLMClient(LLMConfig())
        self.ingestor = AlertIngestor(
            IngestConfig(
                enabled=True,
                token="tok-test-secret",
                target_dir=self.target_dir,
                max_body_bytes=4096,
                max_batch_size=50,
            )
        )
        self.registry = build_default_registry([self.target_dir])
        self.engine = AgentEngine(self.llm, self.registry, self.store)
        self.server = create_server(
            "127.0.0.1",
            0,
            admin_token=ADMIN,
            engine=self.engine,
            store=self.store,
            registry=self.registry,
            llm=self.llm,
            ingestor=self.ingestor,
            project_root=self.root,
        )
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.store.close()
        self._tmp.cleanup()

    def _http(
        self,
        method: str,
        path: str,
        body: object | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        req_headers = dict(headers or {})
        if path.partition("?")[0] != "/api/ingest/alerts":
            req_headers.setdefault("Authorization", f"Bearer {ADMIN}")
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            headers=req_headers,
            method=method,
        )
        try:
            with OPENER.open(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_llm_config_routes(self) -> None:
        code, data = self._http("GET", "/api/llm/config")
        self.assertEqual(code, 200)
        self.assertEqual(data["config"]["provider"], "local")

        with mock.patch.object(
            self.llm,
            "health_check",
            return_value={"ok": True, "models": ["deepseek-chat"], "provider": "gateway", "model": "deepseek-chat"},
        ):
            code, data = self._http(
                "POST",
                "/api/llm/config",
                body={
                    "provider": "gateway",
                    "base_url": "https://gateway.example.com/v1",
                    "api_key": "sk-test-1234567890",
                    "model": "deepseek-chat",
                },
            )
        self.assertEqual(code, 200)
        self.assertTrue(data["health"]["ok"])
        self.assertEqual(data["config"]["api_key_masked"], "sk-***7890")
        self.assertNotIn("api_key", data["config"])

        code, err = self._http("POST", "/api/llm/config", body={"provider": "unknown"})
        self.assertEqual(code, 400)
        self.assertFalse(err["ok"])

    def test_ingest_end_to_end_with_parser_tool(self) -> None:
        # 1. 缺 token -> 401
        code, _ = self._http("POST", "/api/ingest/alerts", body={"host": "PC01"})
        self.assertEqual(code, 401)

        # 2. 超体积 -> 413
        code, _ = self._http(
            "POST",
            "/api/ingest/alerts",
            body={"host": "PC01", "detail": "x" * 5000},
            headers={"Authorization": "Bearer tok-test-secret"},
        )
        self.assertEqual(code, 413)

        # 3. 推入真实天擎/亚信风格中英文字段告警 -> 201
        payload = {
            "source": "../../tianqing",
            "alerts": [
                {
                    "timestamp": "2026-12-26 23:00:00",
                    "主机": "KM-IV-PC099",
                    "ip": "10.12.34.99",
                    "告警类型": "违规外联",
                    "严重程度": "高",
                    "处理状态": "未闭环",
                    "详情": "手机热点访问互联网",
                },
                {
                    "timestamp": "2026-12-26 23:01:00",
                    "host": "KM-V-SRV010",
                    "ip": "10.12.60.10",
                    "alert_type": "病毒木马查杀",
                    "severity": "中",
                    "status": "已闭环",
                    "virus_name": "Trojan.Test",
                },
            ],
        }
        code, created = self._http(
            "POST",
            "/api/ingest/alerts",
            body=payload,
            headers={"X-API-Key": "tok-test-secret"},
        )
        self.assertEqual(code, 201)
        self.assertEqual(created["accepted"], 2)
        self.assertEqual(created["source"], "tianqing")

        # 4. 列表查询可查到刚落盘的文件
        code, listing = self._http("GET", "/api/ingest/files")
        self.assertEqual(code, 200)
        self.assertTrue(listing["token_configured"])
        self.assertEqual(len(listing["files"]), 1)

        # 5. 直接交给现有只读工具 parse_security_alerts 分析
        abs_path = str(self.root / created["file_path"])
        parsed = self.registry.execute("parse_security_alerts", {"file_path": abs_path})
        self.assertTrue(parsed["ok"])
        result = parsed["result"]
        self.assertEqual(result["total_alerts"], 2)
        self.assertEqual(len(result["outbound_violations"]), 1)
        self.assertEqual(len(result["open_alerts"]), 1)


if __name__ == "__main__":
    unittest.main()
