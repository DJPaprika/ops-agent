"""文件访问边界与工具执行边界的回归测试。

所有文件操作都限制在 unittest 临时目录内，不依赖网络、真实业务目录或外部服务。
"""

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path

from agent.tools import (
    ToolRegistry,
    ToolSpec,
    build_default_registry,
    check_cancelled,
)
from agent.tools.file_access import append_alerts

SECRET_TOKEN = "OUTSIDE_ONLY_SECRET_TOKEN_9F3A"


def _try_hardlink(source: Path, target: Path) -> bool:
    """尝试创建硬链接；当前文件系统或平台不支持时返回 False。"""
    try:
        os.link(source, target)
    except (OSError, NotImplementedError, AttributeError):
        return False
    return True


def _try_symlink(target: Path, link: Path, *, is_dir: bool = False) -> bool:
    """尝试创建符号链接；缺少权限或平台不支持时返回 False。"""
    try:
        os.symlink(target, link, target_is_directory=is_dir)
    except (OSError, NotImplementedError, AttributeError):
        return False
    return True


class _FileBoundaryBase(unittest.TestCase):
    """提供隔离的临时目录、允许根目录与默认工具注册表。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        # 解析临时目录本身，避免系统临时路径中的链接干扰 safe_root 的检查。
        self.tmp_path = Path(self._tmp.name).resolve()
        self.root = self.tmp_path / "allowed"
        self.root.mkdir()
        self.outside = self.tmp_path / "outside"
        self.outside.mkdir()
        self.registry = build_default_registry([self.root])


class FileReadBoundaryTest(_FileBoundaryBase):
    """只读工具的扩展名、二进制、链接与截断边界。"""

    def test_read_log_tail_rejects_database_files(self) -> None:
        """SQLite 主库及其 WAL/SHM 文件即使位于允许目录也必须被拒绝。"""
        for name in ("app.db", "app.db-wal", "app.db-shm"):
            path = self.root / name
            path.write_bytes(b"not a text log file\n")
            with self.subTest(name=name):
                result = self.registry.execute("read_log_tail", {"file_path": str(path)})
                self.assertFalse(result["ok"], f"{name} 不应被 read_log_tail 读取")
                self.assertIn("日志文件类型", result.get("error", ""))

    def test_read_log_tail_rejects_nul_binary_disguised_as_log(self) -> None:
        """扩展名为 .log 但含空字节的伪文本文件必须被拒绝。"""
        fake_log = self.root / "fake.log"
        fake_log.write_bytes(b"2026-01-01 INFO normal prefix\x00hidden binary tail\n")
        result = self.registry.execute("read_log_tail", {"file_path": str(fake_log)})
        self.assertFalse(result["ok"], "含空字节的伪文本不能被当作日志读取")
        self.assertIn("二进制", result.get("error", ""))

    def test_binary_marker_outside_the_initial_sample(self):
        path = self.root / "later.log"
        path.write_bytes(b"z" * 5000 + b"\x00" + SECRET_TOKEN.encode())
        read = self.registry.execute("read_log_tail", {"file_path": str(path)})
        self.assertFalse(read["ok"])
        search = self.registry.execute("search_local_files", {"query": SECRET_TOKEN})
        self.assertEqual(search["result"]["matches"], [])

    def assert_link_is_ignored(self, file: Path) -> None:
        result = self.registry.execute("read_log_tail", {"file_path": str(file)})
        self.assertFalse(result["ok"])
        search = self.registry.execute("search_local_files", {"query": SECRET_TOKEN})
        self.assertTrue(search["ok"], search.get("error"))
        self.assertEqual(search["result"]["count"], 0)

    def test_read_and_search_reject_hardlink(self) -> None:
        target, link = self.outside / "secret.log", self.root / "hard.log"
        target.write_text(SECRET_TOKEN, encoding="utf-8")
        if not _try_hardlink(target, link):
            self.skipTest("文件系统不支持硬链接")
        self.assert_link_is_ignored(link)

    def test_read_and_search_reject_symlink(self) -> None:
        target, link = self.outside / "secret.log", self.root / "file.log"
        target.write_text(SECRET_TOKEN, encoding="utf-8")
        if not _try_symlink(target, link):
            self.skipTest("当前系统不允许创建文件符号链接")
        self.assert_link_is_ignored(link)

    def test_read_and_search_reject_directory_symlink(self) -> None:
        (self.outside / "secret.log").write_text(SECRET_TOKEN, encoding="utf-8")
        link = self.root / "dir"
        if not _try_symlink(self.outside, link, is_dir=True):
            self.skipTest("当前系统不允许创建目录符号链接")
        self.assert_link_is_ignored(link / "secret.log")
        result = self.registry.execute("search_local_files", {"query": SECRET_TOKEN, "root": str(link)})
        self.assertFalse(result["ok"])

    def test_large_tail_reports_truncation(self) -> None:
        """尾读超过尾部窗口的大文件时必须给出截断提示。"""
        big_log = self.root / "big.log"
        total_lines = 6000
        payload = "".join(
            f"{index:05d} 2026-01-01T00:00:00Z INFO filler " + "x" * 32 + "\n"
            for index in range(total_lines)
        )
        big_log.write_bytes(payload.encode("utf-8"))
        self.assertGreater(big_log.stat().st_size, 256 * 1024)

        result = self.registry.execute(
            "read_log_tail", {"file_path": str(big_log), "lines": 5}
        )
        self.assertTrue(result["ok"], result.get("error"))
        data = result["result"]
        self.assertTrue(data["truncated"], "大文件尾读必须标记截断")
        self.assertIsNone(data["total_lines"], "无法精确统计全文件行数时应返回 null")
        self.assertEqual(data["returned_lines"], 5)
        self.assertEqual(len(data["content"]), 5)
        self.assertTrue(data["content"][-1].startswith(f"{total_lines - 1:05d} "))

    def test_root_named_path_resolves_after_cwd_change(self) -> None:
        (self.root / "app.log").write_text("correct", encoding="utf-8")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.outside)
        result = self.registry.execute("read_log_tail", {"file_path": "allowed/app.log"})
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(result["result"]["content"], ["correct"])

    def test_duplicate_basename_requires_explicit_root(self) -> None:
        for root in (self.root, self.outside):
            (root / "same.log").write_text(root.name, encoding="utf-8")
        registry = build_default_registry([self.root, self.outside])
        result = registry.execute("read_log_tail", {"file_path": "same.log"})
        self.assertFalse(result["ok"])
        self.assertIn("指定根目录", result.get("error", ""))
        for root in (self.root, self.outside):
            selected = registry.execute("read_log_tail", {"file_path": f"{root.name}/same.log"})
            self.assertTrue(selected["ok"], selected.get("error"))
            self.assertEqual(selected["result"]["content"], [root.name])


class IngestBoundaryTest(_FileBoundaryBase):
    """接入写入器 append_alerts 的链接拒绝边界。"""

    def test_append_alerts_rejects_existing_hardlink(self) -> None:
        """接入目标已存在硬链接时不得写入，外部目标内容保持不变。"""
        outside_target = self.outside / "target.jsonl"
        original = b'{"keep":true}\n'
        outside_target.write_bytes(original)
        ingest_path = self.root / "alerts.jsonl"
        if not _try_hardlink(outside_target, ingest_path):
            self.skipTest("当前平台或文件系统不支持创建硬链接")

        with self.assertRaises(PermissionError):
            append_alerts(self.root, "alerts.jsonl", b'{"evil":true}\n')
        self.assertEqual(outside_target.read_bytes(), original)
        self.assertEqual(ingest_path.read_bytes(), original)

    def test_append_alerts_rejects_existing_symlink(self) -> None:
        """接入目标已存在文件软链时不得写入，外部目标内容保持不变。"""
        outside_target = self.outside / "target.jsonl"
        original = b'{"keep":true}\n'
        outside_target.write_bytes(original)
        ingest_path = self.root / "alerts.jsonl"
        if not _try_symlink(outside_target, ingest_path):
            self.skipTest("当前平台无法创建文件符号链接")

        with self.assertRaises(PermissionError):
            append_alerts(self.root, "alerts.jsonl", b'{"evil":true}\n')
        self.assertEqual(outside_target.read_bytes(), original)


class CooperativeCancellationTest(unittest.TestCase):
    """协作取消：超时返回后，持续检查取消标记的处理器应很快退出。"""

    def test_timeout_cancels_cooperative_handler_quickly(self) -> None:
        registry = ToolRegistry()
        started = threading.Event()
        exited = threading.Event()

        def cooperative_handler(_arguments: dict) -> str:
            started.set()
            try:
                while True:
                    check_cancelled()
                    time.sleep(0.005)
            finally:
                exited.set()

        registry.register(
            ToolSpec(
                name="cooperative_wait",
                description="循环等待并检查取消标记",
                parameters={"type": "object", "properties": {}},
                handler=cooperative_handler,
                timeout_seconds=0.2,
            )
        )

        result = registry.execute("cooperative_wait", {})
        returned_at = time.monotonic()
        self.assertFalse(result["ok"])
        self.assertIn("超时", result["error"])
        self.assertTrue(exited.wait(0.8), "超时返回后处理器未及时退出")
        self.assertLess(time.monotonic() - returned_at, 0.5, "处理器退出耗时过长")
        self.assertTrue(started.is_set())


if __name__ == "__main__":
    unittest.main()
