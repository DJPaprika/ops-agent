"""引擎单元测试：ReAct 多步事件、SQLite 持久化、兜底解析与步数上限。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from agent.engine import AgentEngine
from agent.llm_client import (
    LLMClient,
    LLMConfig,
    LLMResponse,
    ToolCall,
    parse_fallback_tool_calls,
    split_think_tags,
)
from agent.storage import SessionStore
from agent.tools import ToolSpec, ToolRegistry


def make_response(content: str = "", reasoning: str = "", tool_calls=None) -> LLMResponse:
    return LLMResponse(
        content=content,
        reasoning=reasoning,
        tool_calls=list(tool_calls or []),
        raw={"choices": [{"message": {"content": content}}]},
    )


def make_registry() -> ToolRegistry:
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
                "total_lines": 3,
                "returned_lines": 3,
                "content": ["a", "b", "c"],
            },
        )
    )
    return registry


class EngineTestCase(unittest.TestCase):
    """公共夹具：临时 SQLite 与内存工具注册表。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = SessionStore(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.store.close)
        self.registry = make_registry()
        self.llm = MagicMock(spec=LLMClient)
        self.llm.health_check.return_value = {"ok": True, "models": ["fake-model"]}
        self.session = self.store.create_session("测试会话")
        self.events: list[dict] = []

    def build_engine(self, **kwargs) -> AgentEngine:
        return AgentEngine(
            llm=self.llm,
            registry=self.registry,
            store=self.store,
            **kwargs,
        )

    def collect(self, event: dict) -> None:
        self.events.append(event)

    def event_types(self) -> list[str]:
        return [event["type"] for event in self.events]

    @staticmethod
    def call_messages(call) -> list[dict]:
        """兼容 messages 以位置参数或关键字参数传入。"""
        if call.args:
            return call.args[0]
        return call.kwargs["messages"]


class MultiStepReActTest(EngineTestCase):
    """第一步返回工具调用，第二步返回最终答案。"""

    def test_multi_step_sequence_emits_events_and_persists(self) -> None:
        self.llm.chat.side_effect = [
            make_response(
                content="",
                reasoning="需要先读取日志尾部确认事实。",
                tool_calls=[
                    ToolCall(
                        id="call_1",
                        name="read_log_tail",
                        arguments={"file_path": "sample_data/endpoint_alerts.jsonl"},
                    )
                ],
            ),
            make_response(content="## 分析结论\n\n日志尾部显示 3 行内容，无异常。", reasoning=""),
        ]

        engine = self.build_engine()
        result = engine.run_turn(self.session["id"], "帮我看看日志", on_event=self.collect)

        # 事件顺序：thought -> tool_call -> tool_result -> answer -> done
        self.assertEqual(
            self.event_types(),
            ["thought", "tool_call", "tool_result", "answer", "done"],
        )
        thought = self.events[0]
        self.assertEqual(thought["step"], 1)
        self.assertIn("读取日志尾部", thought["content"])

        tool_call = self.events[1]
        self.assertEqual(tool_call["name"], "read_log_tail")
        self.assertEqual(tool_call["arguments"]["file_path"], "sample_data/endpoint_alerts.jsonl")

        tool_result = self.events[2]
        self.assertTrue(tool_result["result"]["ok"])
        self.assertIsInstance(tool_result["duration_ms"], int)

        self.assertEqual(self.events[3]["content"], result["answer"])
        self.assertEqual(self.events[4]["session_id"], self.session["id"])
        self.assertEqual(self.events[4]["steps"], 2)
        self.assertEqual(result["steps"], 2)

        # SQLite 持久化：用户消息、工具调用记录、助手回答
        stored = self.store.get_session(self.session["id"])
        self.assertIsNotNone(stored)
        roles = [message["role"] for message in stored["messages"]]
        self.assertEqual(roles, ["user", "assistant"])
        self.assertEqual(stored["messages"][0]["content"], "帮我看看日志")
        self.assertIn("分析结论", stored["messages"][1]["content"])
        self.assertEqual(len(stored["tool_runs"]), 1)
        run = stored["tool_runs"][0]
        self.assertEqual(run["tool_name"], "read_log_tail")
        self.assertEqual(run["step"], 1)
        self.assertGreaterEqual(run["duration_ms"], 0)

    def test_reasoning_accumulates_into_assistant_message(self) -> None:
        self.llm.chat.side_effect = [
            make_response(
                reasoning="第一步思考",
                tool_calls=[ToolCall(id="call_1", name="read_log_tail", arguments={"file_path": "x"})],
            ),
            make_response(content="最终答案", reasoning="第二步思考"),
        ]
        engine = self.build_engine()
        engine.run_turn(self.session["id"], "问题", on_event=self.collect)

        stored = self.store.get_session(self.session["id"])
        assistant = stored["messages"][-1]
        self.assertEqual(assistant["content"], "最终答案")
        self.assertIn("第一步思考", assistant["reasoning"])
        self.assertIn("第二步思考", assistant["reasoning"])

    def test_messages_sent_to_llm_include_tool_observation(self) -> None:
        self.llm.chat.side_effect = [
            make_response(
                tool_calls=[ToolCall(id="call_1", name="read_log_tail", arguments={"file_path": "a.log"})],
            ),
            make_response(content="完成"),
        ]
        engine = self.build_engine()
        engine.run_turn(self.session["id"], "读取日志")

        second_call_messages = self.call_messages(self.llm.chat.call_args_list[1])
        roles = [message["role"] for message in second_call_messages]
        self.assertEqual(roles[0], "system")
        self.assertIn("tool", roles)
        tool_message = next(message for message in second_call_messages if message["role"] == "tool")
        self.assertEqual(tool_message["tool_call_id"], "call_1")
        self.assertIn("returned_lines", tool_message["content"])


class MaxStepsTest(EngineTestCase):
    """max_steps 上限必须优雅终止无限工具循环。"""

    def test_max_steps_stops_infinite_tool_loop(self) -> None:
        self.llm.chat.return_value = make_response(
            reasoning="继续调用工具",
            tool_calls=[ToolCall(id="call_x", name="read_log_tail", arguments={"file_path": "loop.log"})],
        )
        engine = self.build_engine(max_steps=3)
        result = engine.run_turn(self.session["id"], "无限循环测试", on_event=self.collect)

        self.assertEqual(result["steps"], 3)
        self.assertEqual(self.llm.chat.call_count, 3)
        self.assertIn("最大工具调用步数", result["answer"])
        self.assertEqual(self.event_types()[-2:], ["answer", "done"])
        self.assertEqual(self.event_types().count("tool_call"), 3)
        stored = self.store.get_session(self.session["id"])
        self.assertEqual(len(stored["tool_runs"]), 3)
        self.assertEqual(stored["messages"][-1]["role"], "assistant")

    def test_empty_content_without_tools_falls_back(self) -> None:
        self.llm.chat.return_value = make_response(content="")
        engine = self.build_engine()
        result = engine.run_turn(self.session["id"], "空回复", on_event=self.collect)
        self.assertTrue(result["answer"])
        self.assertEqual(self.event_types()[-1], "done")

    def test_unknown_session_raises(self) -> None:
        engine = self.build_engine()
        with self.assertRaises(ValueError):
            engine.run_turn("missing-session-id", "你好")

    def test_on_event_callback_errors_do_not_break_turn(self) -> None:
        self.llm.chat.return_value = make_response(content="正常回答")

        def broken_callback(_event: dict) -> None:
            raise RuntimeError("回调故意失败")

        engine = self.build_engine()
        result = engine.run_turn(self.session["id"], "问题", on_event=broken_callback)
        self.assertEqual(result["answer"], "正常回答")

    def test_observation_truncated_by_max_obs_chars(self) -> None:
        registry = ToolRegistry()
        registry.register(
            ToolSpec(
                name="big_tool",
                description="返回大结果",
                parameters={"type": "object", "properties": {}},
                handler=lambda _args: {"payload": "x" * 5000},
            )
        )
        self.llm.chat.side_effect = [
            make_response(tool_calls=[ToolCall(id="c1", name="big_tool", arguments={})]),
            make_response(content="完成"),
        ]
        engine = AgentEngine(
            llm=self.llm,
            registry=registry,
            store=self.store,
            max_steps=3,
            max_obs_chars=200,
        )
        engine.run_turn(self.session["id"], "大结果测试")
        second_messages = self.call_messages(self.llm.chat.call_args_list[1])
        tool_message = next(message for message in second_messages if message["role"] == "tool")
        self.assertIn("[truncated]", tool_message["content"])
        self.assertLess(len(tool_message["content"]), 400)
        # 截断后的 observation 仍须是合法 JSON，保证后续工具消息可被模型与存储解析。
        parsed_observation = json.loads(tool_message["content"])
        self.assertTrue(parsed_observation["truncated"])
        self.assertIn("[truncated]", parsed_observation["note"])

    def test_multiple_reports_in_single_step_all_executed(self) -> None:
        """同一步骤请求两份报告时，必须全部执行并合并输出，不得提前返回遗漏第二份。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            file_a = root / "a.jsonl"
            file_b = root / "b.jsonl"
            file_a.write_text(
                json.dumps({"host": "HA", "alert_type": "病毒木马查杀", "severity": "高", "status": "已闭环"}, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            file_b.write_text(
                json.dumps({"host": "HB", "alert_type": "违规外联", "severity": "高", "status": "未闭环"}, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            from agent.tools import build_default_registry
            registry = build_default_registry([root])
            captured_ids: list[str] = []

            def side_effect(messages, tools=None, **kwargs):
                if len(captured_ids) == 0:
                    captured_ids.append("step1")
                    return make_response(
                        tool_calls=[
                            ToolCall(id="p1", name="parse_security_alerts", arguments={"file_path": str(file_a)}),
                            ToolCall(id="p2", name="parse_security_alerts", arguments={"file_path": str(file_b)}),
                        ]
                    )
                tool_msgs = [m for m in messages if m["role"] == "tool"]
                refs = [json.loads(m["content"])["result"]["result_id"] for m in tool_msgs]
                return make_response(
                    tool_calls=[
                        ToolCall(id="r1", name="generate_incident_report", arguments={"title": "报告A", "result_id": refs[0]}),
                        ToolCall(id="r2", name="generate_incident_report", arguments={"title": "报告B", "result_id": refs[1]}),
                    ]
                )

            self.llm.chat.side_effect = side_effect
            engine = AgentEngine(llm=self.llm, registry=registry, store=self.store, max_steps=4)
            result = engine.run_turn(self.session["id"], "生成两份报告", on_event=self.collect)

        self.assertIn("# 报告A", result["answer"])
        self.assertIn("# 报告B", result["answer"])
        stored = self.store.get_session(self.session["id"])
        self.assertEqual(len(stored["tool_runs"]), 4)
        self.assertEqual([r["tool_name"] for r in stored["tool_runs"]], [
            "parse_security_alerts", "parse_security_alerts",
            "generate_incident_report", "generate_incident_report",
        ])

    def test_observation_truncation_keeps_single_long_log_line(self) -> None:
        """单条 4096 字符日志经默认 4000 预算裁剪后，仍须保留可见前缀与 preview_lines。"""
        engine = self.build_engine()
        long_line = "HEADER-" + ("A" * 4096) + "-TAIL"
        raw = {
            "ok": True,
            "result": {
                "file": "app.log",
                "total_lines": 1,
                "returned_lines": 1,
                "content": [long_line],
                "truncated": False,
            },
        }
        obs = engine._truncate_observation(raw)
        self.assertLessEqual(len(obs), engine.max_obs_chars)
        parsed = json.loads(obs)
        self.assertTrue(parsed["truncated"])
        self.assertEqual(parsed["result"]["returned_lines"], 1)
        self.assertEqual(parsed["result"]["preview_lines"], 1)
        self.assertEqual(len(parsed["result"]["content"]), 1)
        self.assertTrue(parsed["result"]["content"][0].startswith("HEADER-"))
        self.assertTrue(parsed["result"]["content"][0].endswith("...[truncated]"))

    def test_observation_truncation_keeps_latest_log_lines(self) -> None:
        """多条较长日志经预算裁剪后，必须保留最新尾部记录而非最前面旧记录。"""
        engine = self.build_engine()
        lines = [f"LOG-{i:03d}-" + ("X" * 180) for i in range(50)]
        raw = {
            "ok": True,
            "result": {
                "file": "app.log",
                "total_lines": 50,
                "returned_lines": 50,
                "content": lines,
                "truncated": False,
            },
        }
        obs = engine._truncate_observation(raw)
        self.assertLessEqual(len(obs), engine.max_obs_chars)
        parsed = json.loads(obs)
        kept = parsed["result"]["content"]
        self.assertGreater(len(kept), 0)
        self.assertEqual(parsed["result"]["preview_lines"], len(kept))
        self.assertEqual(parsed["result"]["returned_lines"], 50)
        self.assertEqual(kept[-1], lines[-1])
        self.assertNotIn(lines[0], kept)


class FallbackParsingTest(unittest.TestCase):
    """`<think>` 与 `<tool_call>` 标签的兜底解析。"""

    def test_split_think_tags(self) -> None:
        text = "前置说明\n<think>第一段思考</think>\n中间\n<think>第二段思考</think>\n最终答案"
        content, reasoning = split_think_tags(text)
        # 标签被移除，正文其余内容保留（实现可能留下空行）
        self.assertNotIn("<think>", content)
        self.assertNotIn("第一段思考", content)
        self.assertIn("前置说明", content)
        self.assertIn("中间", content)
        self.assertIn("最终答案", content)
        self.assertIn("第一段思考", reasoning)
        self.assertIn("第二段思考", reasoning)

    def test_split_think_tags_without_tags(self) -> None:
        content, reasoning = split_think_tags("只有答案")
        self.assertEqual(content, "只有答案")
        self.assertEqual(reasoning, "")

    def test_parse_fallback_tool_calls(self) -> None:
        text = (
            "<tool_call>{\"name\": \"read_log_tail\", \"arguments\": {\"file_path\": \"a.log\"}}</tool_call>\n"
            "<tool_call>{\"name\": \"search_local_files\", \"arguments\": \"{\\\"query\\\": \\\"ops\\\"}\"}</tool_call>\n"
            "以上是调用计划。"
        )
        calls, cleaned = parse_fallback_tool_calls(text)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0].name, "read_log_tail")
        self.assertEqual(calls[0].arguments, {"file_path": "a.log"})
        self.assertEqual(calls[1].name, "search_local_files")
        self.assertEqual(calls[1].arguments, {"query": "ops"})
        self.assertEqual(len({call.id for call in calls}), 2)
        self.assertNotIn("<tool_call>", cleaned)
        self.assertIn("调用计划", cleaned)

    def test_parse_fallback_tool_calls_empty(self) -> None:
        calls, cleaned = parse_fallback_tool_calls("没有工具调用")
        self.assertEqual(calls, [])
        self.assertEqual(cleaned, "没有工具调用")

    def test_parse_fallback_ignores_invalid_json(self) -> None:
        calls, cleaned = parse_fallback_tool_calls("<tool_call>{bad json}</tool_call>")
        self.assertEqual(calls, [])
        self.assertIn("bad json", cleaned)

    def test_llm_client_parses_reasoning_and_fallback_tools(self) -> None:
        """chat() 在无原生 tool_calls 时应回退到文本解析。"""
        client = LLMClient(LLMConfig())
        payload = {
            "choices": [
                {
                    "message": {
                        "content": (
                            "<think>先看看日志</think>\n"
                            "<tool_call>{\"name\": \"read_log_tail\", \"arguments\": {\"file_path\": \"a.log\"}}</tool_call>"
                        )
                    }
                }
            ]
        }

        class FakeResponse:
            def __init__(self, body: bytes) -> None:
                self._body = body

            def read(self, size=-1) -> bytes:
                return self._body if size < 0 else self._body[:size]

            def __enter__(self):
                return self

            def __exit__(self, *exc_info):
                return False

        from unittest.mock import patch

        with patch(
            "agent.llm_client._open_url",
            return_value=FakeResponse(json.dumps(payload).encode("utf-8")),
        ):
            response = client.chat([{"role": "user", "content": "读取日志"}])

        self.assertIn("先看看日志", response.reasoning)
        self.assertEqual(len(response.tool_calls), 1)
        self.assertEqual(response.tool_calls[0].name, "read_log_tail")
        self.assertEqual(response.tool_calls[0].arguments, {"file_path": "a.log"})


if __name__ == "__main__":
    unittest.main()
