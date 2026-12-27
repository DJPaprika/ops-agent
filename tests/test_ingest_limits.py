"""告警接入器 v0.2.0 的校验、落盘与限流边界测试。

全部文件写入均限制在 unittest 临时目录内，仅使用标准库，不接触真实日志、业务库或网络。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from agent.ingest import AlertIngestor, IngestConfig
from agent.tools import build_default_registry
from agent.tools.security_logs import MAX_LINE_CHARS
from web.access import IngestWindow

TOKEN = "tok-ingest-boundary-0123456789"


class IngestLimitsTest(unittest.TestCase):
    """AlertIngestor 的解析、写入、来源消毒与清单边界。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.target_dir = self.root / "logs" / "ingested"
        self.ingestor = AlertIngestor(
            IngestConfig(token=TOKEN, target_dir=self.target_dir)
        )

    def _snapshot_ingested(self) -> dict[str, bytes]:
        """记录临时接入目录中现有 JSONL 文件的内容，用于断言零写入。"""
        if not self.target_dir.exists():
            return {}
        return {
            path.name: path.read_bytes()
            for path in sorted(self.target_dir.glob("*.jsonl"))
        }

    def assert_batch_rejected(self, payload: Any) -> None:
        """断言整批校验失败且未新增、修改任何接入文件。"""
        before = self._snapshot_ingested()
        with self.assertRaises(ValueError):
            self.ingestor.ingest(
                payload, source_override="boundary", project_root=self.root
            )
        self.assertEqual(
            self._snapshot_ingested(), before, "校验失败时整批告警都不应写入"
        )

    def test_invalid_records_leave_batch_unwritten(self) -> None:
        """单条、批量与包装对象混入空白字段、嵌套对象或仅时间戳，整批不得写入。"""
        valid = {"host": "PC-OK", "alert_type": "违规外联"}
        cases = {
            "单条空白字段": {"host": "   ", "detail": "\t", "note": "非业务字段"},
            "批量混入空白字段": [valid, {"host": " ", "severity": ""}],
            "包装对象混入空白字段": {
                "source": "wrapped",
                "alerts": [valid, {"detail": "\t"}],
            },
            "单条嵌套对象": {"host": "PC-01", "detail": {"text": "嵌套"}},
            "批量混入嵌套对象": [
                valid,
                {"host": "PC-02", "severity": {"level": "高"}},
            ],
            "包装对象混入嵌套对象": {
                "source": "wrapped",
                "events": [valid, {"host": "PC-02", "ip": {"value": "10.0.0.1"}}],
            },
            "单条仅时间戳": {
                "source": "single",
                "timestamp": "2026-01-01T00:00:00Z",
            },
            "批量混入仅时间戳": [valid, {"timestamp": "2026-01-01T00:00:00Z"}],
            "包装对象混入仅时间戳": {
                "source": "wrapped",
                "records": [valid, {"timestamp": "2026-01-01T00:00:00Z"}],
            },
        }
        for name, payload in cases.items():
            with self.subTest(name):
                self.assert_batch_rejected(payload)

    def test_overlong_line_rejects_whole_batch(self) -> None:
        """单行超过 256 Ki 字符上限时，整批告警都不得写入。"""
        self.assertEqual(MAX_LINE_CHARS, 256 * 1024)
        valid = {"host": "PC-01", "detail": "正常"}
        oversized = {"host": "PC-02", "detail": "x" * MAX_LINE_CHARS}
        self.assert_batch_rejected([valid, oversized])
        self.assert_batch_rejected(oversized)

    def test_rejects_unparseable_fields_before_append(self):
        good = {"host": "PC"}
        self.ingestor.ingest(good, source_override="boundary")
        for bad in ({"host": "x" * 257}, {"host": "PC", "timestamp": {}},
                    {"host": "PC", "Host": "OTHER"}, {"host": "PC", "severity": False}):
            with self.subTest(fields=list(bad)):
                self.assert_batch_rejected([good, bad])

    def test_jsonl_physical_lines_and_report_match_after_rotation(self):
        # 缩小单文件上限，检查整批跨越边界、重启续写、Unicode 分隔符。
        record = {"host": "PC", "detail": "一\u2028二\u2029三", "status": "未闭环"}
        with mock.patch("agent.ingest._today_tag", return_value="20261227"):
            first = self.ingestor.ingest([record, record])
            original = self.root / first["file_path"]
            before = original.read_bytes()
            with mock.patch("agent.ingest.MAX_SCAN_BYTES", len(before) + len(before) // 2):
                second = self.ingestor.ingest([record, record])
                reopened = AlertIngestor(self.ingestor.config)
                third = reopened.ingest(record)
        self.assertTrue(second["file_path"].endswith("_0001.jsonl"))
        self.assertEqual(second["file_path"], third["file_path"])
        self.assertEqual(original.read_bytes(), before)
        registry = build_default_registry([self.target_dir])
        counts = {}
        for item in reopened.list_files():
            result = registry.execute("parse_security_alerts", {"file_path": item["file_path"]})
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["result"]["valid_count"], item["line_count"])
            counts[item["file_path"]] = item["line_count"]
        self.assertEqual(counts, {first["file_path"]: 2, second["file_path"]: 3})

    def test_chinese_source_is_stable_and_collision_free(self) -> None:
        """中文来源消毒后保持稳定，且不同来源不会共享文件名。"""
        first = AlertIngestor.sanitize_source("天擎终端")
        self.assertEqual(first, AlertIngestor.sanitize_source("天擎终端"))
        other = AlertIngestor.sanitize_source("安恒终端")
        self.assertNotEqual(first, other)
        self.assertTrue(first.isascii() and other.isascii())

        first_result = self.ingestor.ingest(
            {"source": "天擎终端", "alerts": [{"host": "PC-01"}]},
            project_root=self.root,
        )
        other_result = self.ingestor.ingest(
            {"source": "安恒终端", "alerts": [{"host": "PC-02"}]},
            project_root=self.root,
        )
        self.assertEqual(first_result["source"], first)
        self.assertEqual(other_result["source"], other)
        self.assertNotEqual(first_result["file_path"], other_result["file_path"])
        files = self.ingestor.list_files(project_root=self.root)
        self.assertEqual(len(files), 2)
        self.assertEqual(len({item["name"] for item in files}), 2)
        self.assertEqual(sum(item["line_count"] for item in files), 2)

    def test_list_files_refreshes_line_count_after_append(self) -> None:
        """同一文件追加告警后，list_files 的行数与字节数应同步更新。"""
        result = self.ingestor.ingest(
            {"host": "PC-01"}, source_override="counter", project_root=self.root
        )
        path = self.root / result["file_path"]
        initial = self.ingestor.list_files(project_root=self.root)
        self.assertEqual(len(initial), 1)
        self.assertEqual(initial[0]["name"], path.name)
        self.assertEqual(initial[0]["line_count"], 1)
        self.assertEqual(initial[0]["size_bytes"], path.stat().st_size)

        self.ingestor.ingest(
            [{"host": "PC-02"}, {"host": "PC-03"}],
            source_override="counter",
            project_root=self.root,
        )
        updated = self.ingestor.list_files(project_root=self.root)
        self.assertEqual(len(updated), 1)
        self.assertEqual(updated[0]["line_count"], 3)
        self.assertEqual(updated[0]["size_bytes"], path.stat().st_size)
        self.assertGreater(updated[0]["size_bytes"], initial[0]["size_bytes"])

    def test_list_files_returns_none_line_count_over_8mib(self) -> None:
        """超过 8 MiB 的接入文件不统计行数，避免大文件扫描拖慢接口。"""
        self.target_dir.mkdir(parents=True)
        large = self.target_dir / "large_20260101.jsonl"
        line = b'{"host":"PC-LARGE"}\n'
        large.write_bytes(line * ((8 * 1024 * 1024) // len(line) + 2))
        self.assertGreater(large.stat().st_size, 8 * 1024 * 1024)

        items = self.ingestor.list_files(project_root=self.root)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["name"], large.name)
        self.assertGreater(items[0]["size_bytes"], 8 * 1024 * 1024)
        self.assertIsNone(items[0]["line_count"])

    def test_rejects_invalid_and_placeholder_tokens(self) -> None:
        """非 ASCII、含空白或控制字符及示例占位令牌都不得作为接入令牌。"""
        bad_tokens = (
            "令牌token",
            "token with space",
            "token\twith-tab",
            "token\nnewline",
            "change-me",
            "CHANGEME-123",
            "replace-me",
            "<your-token>",
            "your_token",
        )
        for token in bad_tokens:
            with self.subTest(token=token), self.assertRaises(ValueError):
                AlertIngestor(IngestConfig(token=token, target_dir=self.target_dir))
        # 合法令牌可正常初始化并通过鉴权，确认拒绝范围仅限非法与占位值。
        ingestor = AlertIngestor(IngestConfig(token=TOKEN, target_dir=self.target_dir))
        self.assertEqual(ingestor.verify_token(f"Bearer {TOKEN}", None)[0], 200)


class IngestWindowTest(unittest.TestCase):
    """web.access.IngestWindow 的请求数、字节数与过期恢复边界。"""

    def test_request_limit_and_expiry_recovery(self) -> None:
        window = IngestWindow(per_minute=2, bytes_per_minute=1024)
        with mock.patch(
            "web.access.time.monotonic", side_effect=[10.0, 11.0, 12.0, 70.0]
        ) as monotonic:
            self.assertTrue(window.allow(100))
            self.assertTrue(window.allow(100))
            self.assertFalse(window.allow(1), "达到每分钟请求数上限应拒绝")
            self.assertTrue(window.allow(900), "最早请求过期后应恢复请求额度")
        self.assertEqual(monotonic.call_count, 4)

    def test_byte_limit_and_expiry_recovery(self) -> None:
        window = IngestWindow(per_minute=5, bytes_per_minute=100)
        with mock.patch(
            "web.access.time.monotonic", side_effect=[100.0, 101.0, 102.0, 159.9, 160.0]
        ) as monotonic:
            self.assertTrue(window.allow(60))
            self.assertFalse(window.allow(50), "超出每分钟字节上限应拒绝")
            self.assertTrue(window.allow(40))
            self.assertFalse(window.allow(60), "首条请求未过期时仍受字节上限约束")
            self.assertTrue(window.allow(60), "首条请求过期后应恢复字节额度")
        self.assertEqual(monotonic.call_count, 5)


if __name__ == "__main__":
    unittest.main()
