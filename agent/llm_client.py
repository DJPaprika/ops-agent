"""LLM 客户端模块。

仅依赖 Python 标准库，通过 OpenAI 兼容的 HTTP 接口与本地模型服务通信，
并兼容部分模型把工具调用写成 ``<tool_call>`` 文本、把思维链写成 ``<think>`` 标签的情况。
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

# 匹配 <think>...</think> 思维链块，支持跨行
_THINK_PATTERN = re.compile(r"<think>(.*?)</think>", re.IGNORECASE | re.DOTALL)
# 匹配 <tool_call>...</tool_call> 文本工具调用块，支持跨行
_TOOL_CALL_PATTERN = re.compile(r"<tool_call>(.*?)</tool_call>", re.IGNORECASE | re.DOTALL)


@dataclass
class LLMConfig:
    """本地模型服务的连接配置。"""

    base_url: str = "http://127.0.0.1:8080/v1"
    api_key: str = "local"
    model: str = "Qwen3.5-9B"
    temperature: float = 0.2
    timeout_seconds: float = 120.0


@dataclass
class ToolCall:
    """一次工具调用请求。"""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass
class LLMResponse:
    """模型一次回复的解析结果。"""

    content: str = ""
    reasoning: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)


def split_think_tags(text: str) -> tuple[str, str]:
    """分离文本中的 ``<think>`` 思维链。

    返回 ``(剩余正文, 思维链)``；多段思维链用换行符拼接，二者均已去除首尾空白。
    """
    if not text:
        return "", ""
    thoughts: list[str] = []

    def _strip(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        if inner:
            thoughts.append(inner)
        return ""

    remaining = re.sub(
        r"(?m)^[ \t]*<think>(.*?)</think>[ \t]*\r?\n?",
        _strip,
        text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if _THINK_PATTERN.search(remaining):
        remaining = _THINK_PATTERN.sub(_strip, remaining)
    reasoning = "\n".join(thoughts)
    return remaining.strip(), reasoning.strip()


def _coerce_arguments(raw_arguments: Any) -> dict[str, Any]:
    """把工具参数统一转换成字典；无法解析时保留原始内容。"""
    if isinstance(raw_arguments, dict):
        return raw_arguments
    if raw_arguments is None or raw_arguments == "":
        return {}
    if isinstance(raw_arguments, str):
        try:
            parsed = json.loads(raw_arguments)
        except (TypeError, ValueError):
            return {"_raw": raw_arguments}
        if isinstance(parsed, dict):
            return parsed
        return {"_raw": raw_arguments}
    return {"_raw": raw_arguments}


def parse_fallback_tool_calls(text: str) -> tuple[list[ToolCall], str]:
    """解析文本形式的 ``<tool_call>{...}</tool_call>`` 工具调用。

    返回 ``(工具调用列表, 清理后的正文)``。缺少 id 时按顺序生成 ``call_fallback_N``。
    """
    if not text:
        return [], ""

    tool_calls: list[ToolCall] = []

    def _replace(match: re.Match[str]) -> str:
        block = match.group(1)
        try:
            payload = json.loads(block.strip())
        except (TypeError, ValueError):
            return match.group(0)
        if not isinstance(payload, dict):
            return match.group(0)
        name = payload.get("name")
        if not isinstance(name, str) or not name or "arguments" not in payload:
            return match.group(0)
        call_id = payload.get("id")
        if not isinstance(call_id, str) or not call_id:
            call_id = f"call_fallback_{len(tool_calls) + 1}"
        tool_calls.append(
            ToolCall(
                id=call_id,
                name=name,
                arguments=_coerce_arguments(payload.get("arguments")),
            )
        )
        return ""

    cleaned = _TOOL_CALL_PATTERN.sub(_replace, text).strip()
    return tool_calls, cleaned


class LLMClient:
    """面向 OpenAI 兼容接口的轻量客户端。"""

    def __init__(self, config: LLMConfig):
        self.config = config

    # ------------------------------------------------------------------
    # 内部工具方法
    # ------------------------------------------------------------------
    def _endpoint(self, path: str) -> str:
        """拼接接口地址，避免 base_url 末尾斜杠造成重复。"""
        return f"{self.config.base_url.rstrip('/')}/{path.lstrip('/')}"

    def _request_json(
        self,
        url: str,
        payload: dict[str, Any] | None = None,
        method: str = "GET",
    ) -> dict[str, Any]:
        """发起 HTTP 请求并解析 JSON 响应，失败时抛出 RuntimeError。"""
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
        }
        data: bytes | None = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self.config.timeout_seconds) as response:
                body = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")
            except Exception:  # pragma: no cover - 读取错误体失败时忽略
                detail = ""
            raise RuntimeError(
                f"LLM 服务返回 HTTP {exc.code}：{detail[:500] or exc.reason}（地址：{url}）"
            ) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"无法连接 LLM 服务：{exc.reason}（地址：{url}）") from exc
        except TimeoutError as exc:
            raise RuntimeError(f"LLM 请求超时（{self.config.timeout_seconds} 秒）：{url}") from exc
        except OSError as exc:
            raise RuntimeError(f"LLM 请求失败：{exc}（地址：{url}）") from exc

        try:
            parsed = json.loads(body)
        except ValueError as exc:
            raise RuntimeError(f"LLM 返回内容不是合法 JSON：{body[:500]}") from exc
        if not isinstance(parsed, dict):
            raise RuntimeError(f"LLM 返回结构异常，期望 JSON 对象：{body[:500]}")
        return parsed

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------
    def health_check(self) -> dict[str, Any]:
        """探测模型服务是否可用，并返回可用模型列表。"""
        base_url = self.config.base_url
        try:
            data = self._request_json(self._endpoint("models"))
        except RuntimeError as exc:
            return {"ok": False, "error": str(exc), "base_url": base_url}

        models: list[str] = []
        for item in data.get("data") or []:
            if isinstance(item, dict):
                model_id = item.get("id")
                if isinstance(model_id, str) and model_id:
                    models.append(model_id)
            elif isinstance(item, str):
                models.append(item)
        return {"ok": True, "models": models, "base_url": base_url}

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        """发起一次对话补全请求，并解析出正文、思维链与工具调用。"""
        payload: dict[str, Any] = {
            "model": self.config.model,
            "messages": messages,
            "temperature": self.config.temperature,
            "stream": False,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        data = self._request_json(
            self._endpoint("chat/completions"), payload=payload, method="POST"
        )

        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise RuntimeError(f"LLM 返回缺少 choices 字段：{json.dumps(data, ensure_ascii=False)[:500]}")
        first_choice = choices[0]
        if not isinstance(first_choice, dict):
            raise RuntimeError("LLM 返回的 choices[0] 结构异常")
        message = first_choice.get("message")
        if not isinstance(message, dict):
            raise RuntimeError("LLM 返回的 choices[0].message 结构异常")

        raw_content = message.get("content") or ""
        if not isinstance(raw_content, str):
            raw_content = str(raw_content)

        content, think_reasoning = split_think_tags(raw_content)
        reasoning_parts: list[str] = []
        native_reasoning = message.get("reasoning_content") or message.get("reasoning")
        if isinstance(native_reasoning, str) and native_reasoning.strip():
            reasoning_parts.append(native_reasoning.strip())
        if think_reasoning:
            reasoning_parts.append(think_reasoning)
        reasoning = "\n".join(reasoning_parts)

        tool_calls: list[ToolCall] = []
        native_calls = message.get("tool_calls")
        if isinstance(native_calls, list):
            for index, item in enumerate(native_calls, start=1):
                if not isinstance(item, dict):
                    continue
                function = item.get("function")
                if not isinstance(function, dict):
                    function = {}
                name = function.get("name")
                if not isinstance(name, str) or not name:
                    continue
                call_id = item.get("id")
                if not isinstance(call_id, str) or not call_id:
                    call_id = f"call_{index}"
                tool_calls.append(
                    ToolCall(
                        id=call_id,
                        name=name,
                        arguments=_coerce_arguments(function.get("arguments")),
                    )
                )

        if not tool_calls:
            tool_calls, content = parse_fallback_tool_calls(content)

        return LLMResponse(
            content=content.strip(),
            reasoning=reasoning.strip(),
            tool_calls=tool_calls,
            raw=data,
        )
