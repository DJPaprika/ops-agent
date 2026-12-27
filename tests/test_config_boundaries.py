"""v0.2.0 启动配置边界测试。

仅使用 Python 标准库与临时目录，隔离真实环境变量和项目目录；
不启动服务线程，不读取真实日志、业务库或项目 sample_data。
"""

from __future__ import annotations

import contextlib
import os
import tempfile
import unittest
from pathlib import Path
from typing import Iterator
from unittest import mock

import app

ADMIN_TOKEN = "OpsAgent-config-boundary-admin-0123456789"


class ConfigBoundaryTest(unittest.TestCase):
    """覆盖默认白名单、目录边界、令牌、外部来源与端口优先级。"""

    @contextlib.contextmanager
    def patched_app(
        self, root: Path, env: dict[str, str] | None = None
    ) -> Iterator[None]:
        """将项目根目录指向临时目录，并清空或替换进程环境变量。"""
        with mock.patch.object(app, "PROJECT_ROOT", root), mock.patch.dict(
            os.environ, {} if env is None else env, clear=True
        ):
            yield

    def test_default_whitelist_reads_sample_data_from_any_cwd_and_rejects_db(self) -> None:
        """默认白名单可从任意工作目录读取 sample_data，并拒绝默认会话库。"""
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as other:
            root = Path(tmp)
            sample_dir = root / "sample_data"
            sample_dir.mkdir()
            sample = sample_dir / "boundary_demo.log"
            sample.write_text("line-one\nline-two\n", encoding="utf-8")
            previous = os.getcwd()
            with self.patched_app(root):
                os.chdir(other)
                try:
                    server, host, port = app.build_application({}, port_override=0)
                    try:
                        self.assertEqual(host, "127.0.0.1")
                        self.assertGreater(port, 0)
                        result = server.registry.execute(
                            "read_log_tail",
                            {"file_path": "sample_data/boundary_demo.log"},
                        )
                        self.assertTrue(result["ok"], result)
                        self.assertEqual(
                            result["result"]["content"], ["line-one", "line-two"]
                        )
                        self.assertEqual(
                            result["result"]["file"], "sample_data/boundary_demo.log"
                        )
                        db_path = root / "logs" / "ops_agent.db"
                        self.assertTrue(db_path.is_file())
                        denied = server.registry.execute(
                            "read_log_tail", {"file_path": str(db_path)}
                        )
                        self.assertFalse(denied["ok"])
                        self.assertIn("路径不在允许的根目录内", denied["error"])
                    finally:
                        server.server_close()
                        server.store.close()
                finally:
                    os.chdir(previous)

    def test_legacy_whitelist_containing_default_db_fails_without_db(self) -> None:
        """旧白名单包含 logs 根目录时，默认库落入白名单，启动应失败且不建库。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sample_data").mkdir()
            config = {"agent": {"allowed_roots": ["sample_data", "logs"]}}
            with self.patched_app(root):
                with self.assertRaisesRegex(ValueError, "会话库不能位于工具白名单内"):
                    app.build_application(config, port_override=0)
            self.assertFalse((root / "logs" / "ops_agent.db").exists())

    def test_ingest_target_outside_whitelist_fails(self) -> None:
        """接入目录越过显式白名单时启动失败。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sample_data").mkdir()
            config = {
                "agent": {"allowed_roots": ["sample_data"]},
                "ingest": {"target_dir": "logs/ingested"},
            }
            with self.patched_app(root):
                with self.assertRaisesRegex(ValueError, "接入目录必须位于显式配置的允许目录内"):
                    app.build_application(config, port_override=0)
            self.assertFalse((root / "logs" / "ops_agent.db").exists())

    def test_non_loopback_without_admin_token_fails_without_db(self) -> None:
        """非回环监听未配置管理令牌时启动失败且不创建会话库。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sample_data").mkdir()
            config = {"server": {"host": "0.0.0.0"}}
            with self.patched_app(root):
                with self.assertRaisesRegex(
                    ValueError, "非回环监听必须配置 OPS_AGENT_ADMIN_TOKEN"
                ):
                    app.build_application(config, port_override=0)
            self.assertFalse((root / "logs" / "ops_agent.db").exists())

    def test_equal_admin_and_ingest_tokens_fail_without_db(self) -> None:
        """管理与接入令牌相同时启动失败且不创建会话库。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sample_data").mkdir()
            env = {
                "OPS_AGENT_ADMIN_TOKEN": ADMIN_TOKEN,
                "OPS_AGENT_INGEST_TOKEN": ADMIN_TOKEN,
            }
            with self.patched_app(root, env):
                with self.assertRaisesRegex(ValueError, "管理与接入令牌不可相同"):
                    app.build_application({}, port_override=0)
            self.assertFalse((root / "logs" / "ops_agent.db").exists())

    def test_non_https_public_origin_is_rejected(self) -> None:
        """public_origin 非 HTTPS 时启动失败。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sample_data").mkdir()
            env = {
                "OPS_AGENT_ADMIN_TOKEN": ADMIN_TOKEN,
                "OPS_AGENT_PUBLIC_ORIGIN": "http://ops.example.com",
            }
            with self.patched_app(root, env):
                with self.assertRaisesRegex(ValueError, "HTTPS"):
                    app.build_application({}, port_override=0)
            self.assertFalse((root / "logs" / "ops_agent.db").exists())

    def test_default_binding_uses_loopback_and_ephemeral_port(self) -> None:
        """未配置监听地址时默认绑定 127.0.0.1，并使用临时 0 端口。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sample_data").mkdir()
            with self.patched_app(root):
                server, host, port = app.build_application({}, port_override=0)
                try:
                    self.assertEqual(host, "127.0.0.1")
                    self.assertEqual(server.server_address[0], "127.0.0.1")
                    self.assertGreater(port, 0)
                    self.assertEqual(server.server_port, port)
                finally:
                    server.server_close()
                    server.store.close()

    def test_disabled_ingest_needs_no_writable_alert_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sample_data").mkdir()
            for agent in ({}, {"allowed_roots": ["sample_data"]}):
                with self.patched_app(root):
                    config = {"agent": agent, "ingest": {"enabled": False}}
                    server, _, _ = app.build_application(config, port_override=0)
                    try:
                        self.assertIsNone(server.ingestor)
                        self.assertFalse((root / "logs" / "ingested").exists())
                    finally:
                        server.server_close()
                        server.store.close()

    def test_config_precedence_with_ephemeral_port(self) -> None:
        """环境变量覆盖配置，命令行覆盖环境变量，临时端口覆盖非法端口配置。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sample_data").mkdir()
            config = {"server": {"host": "0.0.0.0", "port": 8090}}
            env = {"OPS_AGENT_HOST": "127.0.0.1", "OPS_AGENT_PORT": "not-a-port"}
            with self.patched_app(root, env):
                server, host, port = app.build_application(config, port_override=0)
                try:
                    self.assertEqual(host, "127.0.0.1")
                    self.assertEqual(server.server_address[0], "127.0.0.1")
                    self.assertGreater(port, 0)
                    self.assertEqual(server.server_port, port)
                finally:
                    server.server_close()
                    server.store.close()

            env = {"OPS_AGENT_HOST": "0.0.0.0", "OPS_AGENT_PORT": "not-a-port"}
            with self.patched_app(root, env):
                server, host, port = app.build_application(
                    config, port_override=0, host_override="127.0.0.1"
                )
                try:
                    self.assertEqual(host, "127.0.0.1")
                    self.assertEqual(server.server_address[0], "127.0.0.1")
                    self.assertGreater(port, 0)
                finally:
                    server.server_close()
                    server.store.close()


if __name__ == "__main__":
    unittest.main()
