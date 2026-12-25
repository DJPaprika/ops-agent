"""Agent 引擎模块。

负责把用户消息、会话历史、工具注册表与 LLM 客户端编排成一次完整的多步工具调用回合。
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable

from .llm_client import LLMClient, LLMResponse, ToolCall
from .storage import SessionStore

DEFAULT_SYSTEM_PROMPT = (
    "你是 OpsAgent，一个本地运维与安全日志分析助手。\n"
    "你的职责是帮助用户排查服务器运维问题、分析安全日志、定位异常行为。\n"
    "\n"
    "工作原则：\n"
    "1. 结论必须建立在可验证的事实之上：优先使用已注册的只读工具获取真实数据，"
    "不要凭空猜测。\n"
    "2. 严禁编造任何指标、日志行、进程、端口、IP 或文件名。没有工具结果支撑的内容，"
    "必须明确说明“未获取到相关数据”。\n"
    "3. 工具参数必须来自用户请求或已知事实，不要臆造路径、时间范围与服务名。\n"
    "4. 分析时先说明观察到的证据，再给出推断，最后给出可执行的处置建议。\n"
    "5. 回答使用简体中文，条理清晰；涉及命令时说明其作用与风险。\n"
    "6. 如果工具报错或返回为空，如实说明，并给出下一步排查建议，而不是虚构结果。"
)

_MAX_STEPS_MESSAGE = "已达到最大工具调用步数限制，以上为当前收集到的分析结果。"
_TRUNCATED_SUFFIX = "... [truncated]"


class AgentEngine:
    """多步工具调用引擎。"""

    def __init__(
        self,
        llm: LLMClient,
        registry: Any,
        store: SessionStore,
        max_steps: int = 6,
        max_obs_chars: int = 4000,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
    ):
        self.llm = llm
        self.registry = registry
        self.store = store
        self.max_steps = max_steps
        self.max_obs_chars = max_obs_chars
        self.system_prompt = system_prompt

    # ------------------------------------------------------------------
    # 内部工具方法
    # ------------------------------------------------------------------
    @staticmethod
    def _emit(
        on_event: Callable[[dict[str, Any]], None] | None,
        event_type: str,
        **payload: Any,
    ) -> None:
        """安全地派发事件；回调异常不影响主流程。"""
        if on_event is None:
            return
        try:
            on_event({"type": event_type, **payload})
        except Exception:  # pragma: no cover - 前端回调异常不应中断分析
            pass

    def _build_messages(self, history: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """构造发送给模型的上下文：系统提示 + 历史对话。"""
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self.system_prompt}
        ]
        for item in history:
            role = item.get("role")
            if role not in ("user", "assistant"):
                continue
            messages.append({"role": role, "content": item.get("content") or ""})
        return messages

    @staticmethod
    def _assistant_tool_call_message(resp: LLMResponse) -> dict[str, Any]:
        """把带工具调用的回复转换成 OpenAI 格式的 assistant 消息。"""
        return {
            "role": "assistant",
            "content": resp.content or "",
            "tool_calls": [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(call.arguments, ensure_ascii=False, default=str),
                    },
                }
                for call in resp.tool_calls
            ],
        }

    def _truncate_observation(self, result: Any) -> str:
        """把工具结果序列化为 JSON 文本，并按上限截断。"""
        try:
            text = json.dumps(result, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(result)
        if self.max_obs_chars > 0 and len(text) > self.max_obs_chars:
            text = text[: self.max_obs_chars] + _TRUNCATED_SUFFIX
        return text

    def _execute_tool(self, call: ToolCall) -> tuple[dict[str, Any], int]:
        """执行单个工具调用，返回结果与耗时（毫秒）。"""
        started = time.perf_counter()
        try:
            result = self.registry.execute(call.name, call.arguments)
        except Exception as exc:  # 工具异常转换为结构化结果，避免中断整轮对话
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        duration_ms = int((time.perf_counter() - started) * 1000)
        if not isinstance(result, dict):
            result = {"ok": True, "result": result}
        return result, duration_ms

    def _finish(
        self,
        session_id: str,
        step: int,
        answer: str,
        reasoning: str,
        on_event: Callable[[dict[str, Any]], None] | None,
    ) -> dict[str, Any]:
        """持久化最终回答并派发结束事件。"""
        self.store.add_message(session_id, "assistant", answer, reasoning=reasoning)
        self._emit(on_event, "answer", step=step, content=answer)
        self._emit(on_event, "done", session_id=session_id, steps=step)
        return {
            "session_id": session_id,
            "answer": answer,
            "reasoning": reasoning,
            "steps": step,
        }

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------
    def run_turn(
        self,
        session_id: str,
        user_message: str,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """执行一轮完整对话，直到模型给出最终回答或用尽最大步数。"""
        if self.store.get_session(session_id) is None:
            raise ValueError(f"会话不存在：{session_id}")

        self.store.add_message(session_id, "user", user_message)

        # 重新读取会话，使刚写入的用户消息进入本轮上下文
        session = self.store.get_session(session_id) or {}
        messages = self._build_messages(session.get("messages") or [])
        thoughts: list[str] = []
        step = 0

        for step in range(1, self.max_steps + 1):
            try:
                tools = self.registry.openai_schemas()
            except Exception:
                tools = []

            resp = self.llm.chat(messages, tools=tools)

            if resp.reasoning:
                thoughts.append(resp.reasoning)
                self._emit(on_event, "thought", step=step, content=resp.reasoning)

            if not resp.tool_calls:
                answer = (resp.content or "").strip()
                if not answer:
                    answer = (
                        "模型未返回有效内容，请检查本地模型服务是否正常，"
                        "或补充更多上下文后重试。"
                    )
                return self._finish(
                    session_id, step, answer, "\n".join(thoughts), on_event
                )

            messages.append(self._assistant_tool_call_message(resp))

            for call in resp.tool_calls:
                self._emit(
                    on_event,
                    "tool_call",
                    step=step,
                    id=call.id,
                    name=call.name,
                    arguments=call.arguments,
                )
                result, duration_ms = self._execute_tool(call)
                observation = self._truncate_observation(result)
                self.store.add_tool_run(
                    session_id,
                    step,
                    call.name,
                    call.arguments,
                    result,
                    duration_ms,
                )
                self._emit(
                    on_event,
                    "tool_result",
                    step=step,
                    id=call.id,
                    name=call.name,
                    result=result,
                    duration_ms=duration_ms,
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "name": call.name,
                        "content": observation,
                    }
                )

        # 用尽全部步数仍未得到最终回答：给出收尾说明
        answer = _MAX_STEPS_MESSAGE
        return self._finish(
            session_id, max(step, 1), answer, "\n".join(thoughts), on_event
        )
