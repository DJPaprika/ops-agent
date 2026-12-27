"""工具层单元测试：解析、报告、路径安全与注册表行为（不依赖真实 LLM / 网络）。

所有工具调用都经由 `ToolRegistry.execute`，与工具内部实现（工厂或绑定函数）解耦。
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from agent.tools import ToolRegistry, ToolSpec, build_default_registry

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = PROJECT_ROOT / "sample_data"


class ParseSecurityAlertsTest(unittest.TestCase):
    """校验 JSONL 与 CSV 两类样本的统计结果。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = build_default_registry([SAMPLE_DIR])
        cls.jsonl_path = SAMPLE_DIR / "endpoint_alerts.jsonl"
        cls.csv_path = SAMPLE_DIR / "av_daily.csv"

    def test_sample_files_exist(self) -> None:
        self.assertTrue(self.jsonl_path.is_file(), "缺少 sample_data/endpoint_alerts.jsonl")
        self.assertTrue(self.csv_path.is_file(), "缺少 sample_data/av_daily.csv")

    def test_parse_jsonl_alerts(self) -> None:
        result = self.registry.execute(
            "parse_security_alerts", {"file_path": str(self.jsonl_path)}
        )
        self.assertTrue(result["ok"], result.get("error"))
        data = result["result"]
        self.assertEqual(data["total_alerts"], 12)
        self.assertEqual(sum(data["by_type"].values()), 12)
        self.assertEqual(sum(data["by_severity"].values()), 12)
        self.assertEqual(sum(data["by_status"].values()), 12)
        self.assertTrue(data["top_hosts"])
        self.assertLessEqual(len(data["top_hosts"]), 5)
        self.assertIsInstance(data["open_alerts"], list)
        self.assertIsInstance(data["outbound_violations"], list)
        # 样本含违规外联与未闭环记录
        self.assertGreaterEqual(len(data["outbound_violations"]), 1)
        self.assertGreaterEqual(len(data["open_alerts"]), 1)

    def test_parse_csv_av_daily(self) -> None:
        result = self.registry.execute("parse_security_alerts", {"file_path": str(self.csv_path)})
        self.assertTrue(result["ok"], result.get("error"))
        data = result["result"]
        self.assertEqual(data["total_alerts"], 10)
        self.assertEqual(sum(data["by_status"].values()), 10)
        self.assertTrue(data["top_hosts"])

    def test_missing_file_returns_error(self) -> None:
        result = self.registry.execute(
            "parse_security_alerts", {"file_path": str(SAMPLE_DIR / "not_exists.jsonl")}
        )
        self.assertFalse(result["ok"])


class GenerateIncidentReportTest(unittest.TestCase):
    """报告生成必须包含标题与班次，并输出 Markdown。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = build_default_registry([SAMPLE_DIR])

    def _generate(self, title: str, summary: object, shift: str) -> dict:
        result = self.registry.execute(
            "generate_incident_report",
            {"title": title, "summary_data": summary, "shift": shift},
        )
        self.assertTrue(result["ok"], result.get("error"))
        return result["result"]

    def test_report_contains_title_and_shift(self) -> None:
        report = self._generate(
            "护网终端告警日报",
            {"total_alerts": 12, "by_severity": {"高": 4, "中": 5, "低": 3}},
            "白班",
        )
        markdown = report["markdown"]
        self.assertIn("护网终端告警日报", markdown)
        self.assertIn("白班", markdown)
        # 统计内容需以某种形式（字段名或数值）出现在报告中
        self.assertTrue("total_alerts" in markdown or "12" in markdown)
        self.assertTrue(report["generated_at"])

    def test_report_accepts_json_string_summary(self) -> None:
        report = self._generate(
            "病毒查杀日报",
            json.dumps({"total_alerts": 10, "top_hosts": []}, ensure_ascii=False),
            "夜班",
        )
        self.assertIn("夜班", report["markdown"])
        self.assertTrue("total_alerts" in report["markdown"] or "10" in report["markdown"])


class PathSafetyTest(unittest.TestCase):
    """路径穿越与越界访问必须被拒绝（ok=False）。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "allowed"
        self.root.mkdir(parents=True)
        (self.root / "app.log").write_text("line-1\nline-2\nerror: disk full\n", encoding="utf-8")
        (self.root / "notes.txt").write_text("ops-agent sample notes\n", encoding="utf-8")
        self.outside = Path(self._tmp.name) / "secret.txt"
        self.outside.write_text("should never be read\n", encoding="utf-8")
        self.registry = build_default_registry([self.root])

    def test_search_inside_allowed_root(self) -> None:
        result = self.registry.execute(
            "search_local_files", {"query": "ops-agent", "root": str(self.root)}
        )
        self.assertTrue(result["ok"], result.get("error"))
        data = result["result"]
        self.assertGreaterEqual(data["count"], 1)
        self.assertTrue(any("notes.txt" in item["file"] for item in data["matches"]))

    def test_read_log_tail_inside_allowed_root(self) -> None:
        result = self.registry.execute(
            "read_log_tail", {"file_path": str(self.root / "app.log"), "lines": 2}
        )
        self.assertTrue(result["ok"], result.get("error"))
        data = result["result"]
        self.assertEqual(data["returned_lines"], 2)
        self.assertEqual(len(data["content"]), 2)
        self.assertIn("disk full", "\n".join(data["content"]))

    def test_read_log_tail_with_pattern(self) -> None:
        result = self.registry.execute(
            "read_log_tail",
            {"file_path": str(self.root / "app.log"), "lines": 10, "pattern": "error"},
        )
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(result["result"]["returned_lines"], 1)

    def test_read_log_tail_rejects_traversal(self) -> None:
        traversal = str(self.root / ".." / "secret.txt")
        result = self.registry.execute("read_log_tail", {"file_path": traversal})
        self.assertFalse(result["ok"], "路径穿越必须被拒绝")

    def test_search_rejects_traversal_root(self) -> None:
        result = self.registry.execute(
            "search_local_files", {"query": "should", "root": str(self.root / "..")}
        )
        self.assertFalse(result["ok"], "允许目录之外的 root 必须被拒绝")

    def test_read_log_tail_outside_root_rejected(self) -> None:
        result = self.registry.execute("read_log_tail", {"file_path": str(self.outside)})
        self.assertFalse(result["ok"])

    def test_read_log_tail_window_aligned_boundary_keeps_all_lines(self) -> None:
        """窗口起始位置紧跟换行符时，不得误丢首条完整记录；落于行中则应丢弃残缺首行。"""
        from agent.tools.local_ops import MAX_TAIL_BYTES

        assert MAX_TAIL_BYTES % 256 == 0
        line_len = MAX_TAIL_BYTES // 256
        # 每行精确占 line_len 字节（含 \n），第 1 行在窗口之前，后 256 行恰好填满 MAX_TAIL_BYTES。
        prefix = "P" * (line_len - 1) + "\n"
        tail_lines = [f"{i:04d}-" + ("A" * (line_len - 6)) for i in range(256)]
        aligned_file = self.root / "aligned.log"
        aligned_file.write_bytes((prefix + "".join(s + "\n" for s in tail_lines)).encode("utf-8"))
        res_aligned = self.registry.execute(
            "read_log_tail", {"file_path": str(aligned_file), "lines": 300}
        )
        self.assertTrue(res_aligned["ok"], res_aligned.get("error"))
        self.assertEqual(res_aligned["result"]["returned_lines"], 256)
        self.assertEqual(res_aligned["result"]["content"][0], tail_lines[0])
        self.assertEqual(res_aligned["result"]["content"][-1], tail_lines[-1])

        # 前置字节使窗口起点刚好落在第 0 条记录中间，应丢弃残缺首行并保留 255 条完整记录。
        unaligned_file = self.root / "unaligned.log"
        # 在第一行前再加 10 字节，同时让末尾行保持整行偏移：直接构造 257 行但只多读出第 0 行后半段。
        partial_head = "HEAD" + ("B" * (line_len - 5)) + "\n"
        # 让最后 255 行 + 1 个半行恰好大于 MAX_TAIL_BYTES，使 start 落在第一条有效行中间。
        unaligned_lines = [f"{i:04d}-" + ("A" * (line_len - 6)) for i in range(256)]
        # 在尾部追加 10 字节内容（带换行），窗口起点就会落入第 0 行中间第 10 字节处。
        unaligned_file.write_bytes(
            (partial_head + "".join(s + "\n" for s in unaligned_lines) + "TAIL12345\n").encode("utf-8")
        )
        res_unaligned = self.registry.execute(
            "read_log_tail", {"file_path": str(unaligned_file), "lines": 300}
        )
        self.assertTrue(res_unaligned["ok"], res_unaligned.get("error"))
        self.assertEqual(res_unaligned["result"]["returned_lines"], 256)
        self.assertEqual(res_unaligned["result"]["content"][0], unaligned_lines[1])
        self.assertEqual(res_unaligned["result"]["content"][-1], "TAIL12345")


class ToolRegistryBehaviorTest(unittest.TestCase):
    """注册表：未知工具、非法参数、超时与异常处理。"""

    def setUp(self) -> None:
        self.registry = ToolRegistry()

    def test_unknown_tool_returns_error(self) -> None:
        result = self.registry.execute("no_such_tool", {})
        self.assertFalse(result["ok"])
        self.assertIn("未知工具", result["error"])

    def test_invalid_json_arguments(self) -> None:
        self.registry.register(
            ToolSpec(
                name="echo",
                description="回显参数",
                parameters={"type": "object", "properties": {}},
                handler=lambda args: args,
            )
        )
        result = self.registry.execute("echo", "{not-json")
        self.assertFalse(result["ok"])

    def test_timeout_returns_error(self) -> None:
        def slow_handler(_args: dict) -> str:
            time.sleep(0.5)
            return "done"

        self.registry.register(
            ToolSpec(
                name="slow",
                description="故意超时",
                parameters={"type": "object", "properties": {}},
                handler=slow_handler,
                timeout_seconds=0.05,
            )
        )
        result = self.registry.execute("slow", {})
        self.assertFalse(result["ok"])
        self.assertTrue(result["error"])

    def test_handler_exception_is_captured(self) -> None:
        def boom(_args: dict) -> str:
            raise RuntimeError("工具内部错误")

        self.registry.register(
            ToolSpec(
                name="boom",
                description="抛异常",
                parameters={"type": "object", "properties": {}},
                handler=boom,
            )
        )
        result = self.registry.execute("boom", {})
        self.assertFalse(result["ok"])
        self.assertIn("工具内部错误", result["error"])

    def test_default_registry_has_five_tools(self) -> None:
        registry = build_default_registry([SAMPLE_DIR])
        names = {spec["name"] for spec in registry.list_specs()}
        self.assertEqual(
            names,
            {
                "parse_security_alerts",
                "generate_incident_report",
                "inspect_system_health",
                "search_local_files",
                "read_log_tail",
            },
        )
        schemas = registry.openai_schemas()
        self.assertEqual(len(schemas), 5)
        for schema in schemas:
            self.assertEqual(schema["type"], "function")
            self.assertIn("name", schema["function"])
            self.assertIn("parameters", schema["function"])


if __name__ == "__main__":
    unittest.main()
