"""安全告警统计与事件报告回归测试。

覆盖样例统计、外层结果解包、截断输入校验、半份/无效/冲突数据降级，
以及真实全闭环与真空数据报告。仅使用标准库与临时目录，不访问真实日志或网络。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent.tools import build_default_registry
from agent.tools.security_logs import generate_incident_report

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE_JSONL = PROJECT_ROOT / "sample_data" / "endpoint_alerts.jsonl"


def _closed_summary(total: int = 2) -> dict:
    """构造一份完整且无未闭环/外联记录的全闭环统计结果。"""
    return {
        "total_alerts": total,
        "valid_count": total,
        "invalid_count": 0,
        "skipped_count": 0,
        "complete": True,
        "truncated": False,
        "open_count": 0,
        "outbound_count": 0,
        "by_type": {"病毒木马查杀": total},
        "by_severity": {"高": total},
        "by_status": {"已闭环": total},
        "top_hosts": [],
        "open_alerts": [],
        "outbound_violations": [],
    }


def _empty_summary() -> dict:
    """构造零有效告警的真空统计结果。"""
    return {
        "total_alerts": 0,
        "valid_count": 0,
        "invalid_count": 0,
        "skipped_count": 0,
        "complete": True,
        "truncated": False,
        "open_count": 0,
        "outbound_count": 0,
        "by_type": {},
        "by_severity": {},
        "by_status": {},
        "top_hosts": [],
        "open_alerts": [],
        "outbound_violations": [],
    }


class SecuritySummaryRegressionTest(unittest.TestCase):
    """针对安全统计摘要与事件报告修复点的回归测试。"""

    def test_sample_counts_12_7_3(self) -> None:
        """样例 JSONL 应统计为总数 12、未闭环 7、违规外联 3。"""
        registry = build_default_registry([SAMPLE_JSONL.parent])
        result = registry.execute("parse_security_alerts", {"file_path": str(SAMPLE_JSONL)})
        self.assertTrue(result["ok"], result.get("error"))
        data = result["result"]
        self.assertEqual(data["total_alerts"], 12)
        self.assertEqual(data["open_count"], 7)
        self.assertEqual(data["outbound_count"], 3)
        self.assertTrue(data["complete"])
        report = generate_incident_report("终端告警值班报告", data)["markdown"]
        self.assertIn("告警总数：12 条", report)
        self.assertIn("违规外联：3 条", report)
        self.assertIn("未闭环告警：7 条", report)
        self.assertNotIn("无法判断", report)

    def test_ok_envelope_is_unwrapped_safely(self) -> None:
        """外层 {ok: True, result: ...} 应安全解包，失败信封应拒绝。"""
        data = _closed_summary()
        markdown = generate_incident_report("闭环日报", {"ok": True, "result": data})["markdown"]
        self.assertIn("闭环日报", markdown)
        self.assertIn("告警总数：2 条", markdown)
        self.assertIn("本时段告警均已闭环", markdown)
        self.assertNotIn("无法判断", markdown)
        with self.assertRaises(ValueError):
            generate_incident_report("失败结果", {"ok": False, "error": "解析失败"})
        with self.assertRaises(ValueError):
            generate_incident_report("无效结果", {"ok": True, "result": ["不是字典"]})

    def test_truncated_json_raises_value_error(self) -> None:
        """截断 JSON 字符串与标记截断的外层信封都必须抛出 ValueError。"""
        truncated = '{"total_alerts": 12, "by_status": {"未闭环": 7'
        with self.assertRaises(ValueError):
            generate_incident_report("截断统计", truncated)
        envelope = {"ok": True, "truncated": True, "result": _closed_summary()}
        with self.assertRaises(ValueError):
            generate_incident_report("截断信封", envelope)

    def test_half_report_downgrades_and_never_claims_closed(self) -> None:
        """半份统计必须标注无法判断，且不得声称均已闭环。"""
        data = {
            "total_alerts": 5,
            "valid_count": 5,
            "invalid_count": 0,
            "skipped_count": 0,
            "complete": False,
            "open_count": 1,
            "open_alerts": [{"host": "H1", "status": "未闭环"}],
            "by_status": {"未闭环": 1, "已闭环": 4},
            "by_type": {"双网卡告警": 5},
            "by_severity": {"中": 5},
        }
        markdown = generate_incident_report("半份统计", data)["markdown"]
        self.assertIn("无法判断", markdown)
        self.assertIn("统计完整性未确认，请核验原始文件。", markdown)
        self.assertNotIn("均已闭环", markdown)
        self.assertNotIn("未发现违规外联", markdown)

    def test_invalid_lines_are_counted_without_false_conclusion(self) -> None:
        """无效行只计入无效数量，不能混入有效总数，也不能触发闭环结论。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "alerts"
            root.mkdir()
            path = root / "mix.jsonl"
            lines = [
                json.dumps(
                    {"host": "H1", "alert_type": "病毒木马查杀", "severity": "高", "status": "已闭环"},
                    ensure_ascii=False,
                ),
                json.dumps(
                    {"host": "H2", "alert_type": "双网卡告警", "severity": "中", "status": "已修复"},
                    ensure_ascii=False,
                ),
                '{"host": "H3", "alert_type": ',
            ]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            registry = build_default_registry([root])
            result = registry.execute("parse_security_alerts", {"file_path": str(path)})
        self.assertTrue(result["ok"], result.get("error"))
        data = result["result"]
        self.assertEqual(data["total_alerts"], 2)
        self.assertEqual(data["invalid_count"], 1)
        self.assertEqual(data["skipped_count"], 1)
        self.assertFalse(data["complete"])
        self.assertEqual(data["open_count"], 0)
        report = generate_incident_report("含无效行日报", {"ok": True, "result": data})["markdown"]
        self.assertIn("有 1 条无效记录", report)
        self.assertIn("无法判断", report)
        self.assertNotIn("均已闭环", report)
        self.assertNotIn("未发现违规外联", report)

    def test_conflicting_counts_downgrade_to_unknown(self) -> None:
        """状态分布与未闭环计数冲突时，报告必须降级为无法判断。"""
        data = _closed_summary(total=2)
        # 制造冲突：状态分布显示仍有 2 条未闭环，但 open_count 却声称 0。
        data["by_status"] = {"未闭环": 2}
        markdown = generate_incident_report("冲突统计", data)["markdown"]
        self.assertIn("未闭环告警：数据不足，无法判断", markdown)
        self.assertIn("数据不完整或存在冲突，无法判断", markdown)
        self.assertNotIn("均已闭环", markdown)

    def test_record_text_cannot_create_headings_links_or_extra_table_columns(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "text.jsonl"
            alert = {"host": "主机|额外", "alert_type": "异常\n## 伪造标题", "status": "处理中",
                     "detail": "[显示](https://example.invalid/)\u2028## 另一标题"}
            file.write_text(json.dumps(alert), encoding="utf-8")
            summary = build_default_registry([file.parent]).execute(
                "parse_security_alerts", {"file_path": str(file)}
            )
        report = generate_incident_report("白班\r## 错误", summary)["markdown"]
        self.assertNotIn("\n## 伪造", report)
        self.assertNotIn("\n## 错误", report)
        self.assertNotIn("[显示](", report)
        self.assertNotIn("\u2028", report)
        row = next(line for line in report.splitlines() if line.startswith("|") and "主机｜额外" in line)
        self.assertEqual(row.count("|"), 8)

    def test_genuine_all_closed_report(self) -> None:
        """完整数据且确实全闭环时，才允许输出均已闭环与未发现外联。"""
        report = generate_incident_report("真实闭环日报", _closed_summary(total=3))["markdown"]
        self.assertIn("告警总数：3 条", report)
        self.assertIn("违规外联：0 条", report)
        self.assertIn("未闭环告警：0 条", report)
        self.assertIn("本时段告警均已闭环", report)
        self.assertIn("本时段未发现违规外联", report)
        self.assertNotIn("无法判断", report)

    def test_empty_data_is_not_reported_as_closed(self) -> None:
        """零有效告警的真空数据应说明无有效记录，而不是宣称均已闭环。"""
        markdown = generate_incident_report("真空统计", _empty_summary())["markdown"]
        self.assertIn("告警总数：0 条", markdown)
        self.assertEqual(markdown.count("本次输入没有有效告警记录。"), 2)
        self.assertNotIn("均已闭环", markdown)
        self.assertNotIn("未发现违规外联", markdown)
        self.assertNotIn("无法判断", markdown)

    def test_alias_conflict_marks_invalid_and_downgrades(self) -> None:
        """status 与 state 别名取值冲突时必须计为无效并降级报告。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "alerts"
            root.mkdir()
            path = root / "alias_conflict.jsonl"
            path.write_text(
                json.dumps(
                    {
                        "host": "H1",
                        "alert_type": "病毒木马查杀",
                        "status": "closed",
                        "state": "open",
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            result = build_default_registry([root]).execute(
                "parse_security_alerts", {"file_path": str(path)}
            )
        self.assertTrue(result["ok"], result.get("error"))
        data = result["result"]
        self.assertEqual(data["valid_count"], 0)
        self.assertEqual(data["invalid_count"], 1)
        self.assertFalse(data["complete"])
        self.assertFalse(data["status_complete"])
        self.assertFalse(data["outbound_complete"])
        report = generate_incident_report("别名冲突报告", data)["markdown"]
        self.assertIn("无法判断", report)
        self.assertNotIn("均已闭环", report)
        self.assertNotIn("未发现违规外联", report)

    def test_jsonl_duplicate_keys_are_rejected_as_invalid(self) -> None:
        """JSONL 同行重复键必须判定为无效，防止后值静默覆盖前值。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "alerts"
            root.mkdir()
            path = root / "dup_key.jsonl"
            path.write_text(
                '{"host":"H1","alert_type":"病毒木马查杀","status":"open","status":"closed"}\n',
                encoding="utf-8",
            )
            result = build_default_registry([root]).execute(
                "parse_security_alerts", {"file_path": str(path)}
            )
        self.assertTrue(result["ok"], result.get("error"))
        data = result["result"]
        self.assertEqual(data["valid_count"], 0)
        self.assertEqual(data["invalid_count"], 1)
        report = generate_incident_report("重复键报告", data)["markdown"]
        self.assertIn("无法判断", report)
        self.assertNotIn("均已闭环", report)

    def test_csv_duplicate_status_columns_conflict_rejected(self) -> None:
        """CSV 存在重复 status 列且取值冲突时必须判定为无效。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "alerts"
            root.mkdir()
            path = root / "dup_col.csv"
            path.write_text(
                "host,alert_type,status,status\nH1,病毒木马查杀,open,closed\n",
                encoding="utf-8",
            )
            result = build_default_registry([root]).execute(
                "parse_security_alerts", {"file_path": str(path)}
            )
        self.assertTrue(result["ok"], result.get("error"))
        data = result["result"]
        self.assertEqual(data["valid_count"], 0)
        self.assertEqual(data["invalid_count"], 1)
        report = generate_incident_report("CSV 重复列报告", data)["markdown"]
        self.assertIn("无法判断", report)
        self.assertNotIn("均已闭环", report)

    def test_missing_outbound_evidence_downgrades_outbound_only(self) -> None:
        """仅有主机与闭环状态、缺少告警类型与详情时，违规外联必须无法判断。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "alerts"
            root.mkdir()
            path = root / "no_outbound_evidence.jsonl"
            path.write_text(
                json.dumps({"host": "H1", "status": "closed"}, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            result = build_default_registry([root]).execute(
                "parse_security_alerts", {"file_path": str(path)}
            )
        self.assertTrue(result["ok"], result.get("error"))
        data = result["result"]
        self.assertEqual(data["valid_count"], 1)
        self.assertEqual(data["invalid_count"], 0)
        self.assertTrue(data["complete"])
        self.assertTrue(data["status_complete"])
        self.assertFalse(data["outbound_complete"])
        self.assertEqual(data["missing_status_count"], 0)
        self.assertEqual(data["missing_outbound_evidence_count"], 1)
        report = generate_incident_report("缺外联证据报告", data)["markdown"]
        self.assertIn("违规外联：数据不足，无法判断", report)
        self.assertIn("缺少告警类型与详情字段", report)
        self.assertNotIn("未发现违规外联", report)
        self.assertIn("本时段告警均已闭环", report)


if __name__ == "__main__":
    unittest.main()
