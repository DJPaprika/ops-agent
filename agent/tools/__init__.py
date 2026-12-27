"""工具注册表：定义工具规格、注册、执行与路径安全校验。

本模块仅依赖 Python 标准库，所有工具均为只读操作。
"""

from __future__ import annotations

import concurrent.futures
import json
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .file_access import display_path, open_allowed_text, resolve_allowed_path, safe_root

# 在任务真正退出后才释放名额。等待超时不能回收一个仍在执行的工作线程。
_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="ops-tool")
_SLOTS = threading.BoundedSemaphore(4)
_BUDGET: ContextVar[tuple[float, threading.Event | None] | None] = ContextVar(
    "tool_budget", default=None
)


def check_cancelled() -> None:
    budget = _BUDGET.get()
    if budget is not None:
        deadline, stop = budget
        if time.monotonic() >= deadline or (stop is not None and stop.is_set()):
            raise TimeoutError("工具执行已取消或超时")


@dataclass
class ToolSpec:
    """单个工具的元数据与执行句柄。"""

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[dict[str, Any]], Any]
    timeout_seconds: float = 15.0


class ToolRegistry:
    """工具注册表：负责注册、导出 schema 与安全执行。"""

    def __init__(self) -> None:
        self._specs: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        """注册一个工具；同名工具会被覆盖。"""
        if not isinstance(spec, ToolSpec):
            raise TypeError("register 仅接受 ToolSpec 实例")
        self._specs[spec.name] = spec

    def list_specs(self) -> list[dict[str, Any]]:
        """返回所有工具的简要信息列表。"""
        return [
            {
                "name": spec.name,
                "description": spec.description,
                "parameters": spec.parameters,
            }
            for spec in self._specs.values()
        ]

    def openai_schemas(self) -> list[dict[str, Any]]:
        """返回 OpenAI function calling 格式的工具 schema 列表。"""
        return [
            {
                "type": "function",
                "function": {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": spec.parameters,
                },
            }
            for spec in self._specs.values()
        ]

    def execute(self, name: str, arguments: dict[str, Any] | str, *,
                stop: threading.Event | None = None, deadline: float | None = None) -> dict[str, Any]:
        """执行指定工具，统一返回 {"ok": bool, ...} 结构，永不向调用方抛异常。"""
        spec = self._specs.get(name)
        if spec is None:
            return {"ok": False, "error": f"未知工具: {name}"}

        try:
            args = self._parse_arguments(arguments)
            self._validate_arguments(spec, args)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        until = time.monotonic() + spec.timeout_seconds
        if deadline is not None:
            until = min(until, deadline)

        def work() -> Any:
            token = _BUDGET.set((until, stop))
            try:
                check_cancelled()
                return spec.handler(args)
            finally:
                _BUDGET.reset(token)

        if not _SLOTS.acquire(blocking=False):
            return {"ok": False, "error": "工具执行繁忙，请稍后重试"}
        try:
            future = _POOL.submit(work)
        except RuntimeError:
            _SLOTS.release()
            return {"ok": False, "error": "工具执行器已关闭"}
        future.add_done_callback(lambda _: _SLOTS.release())
        try:
            while True:
                if stop is not None and stop.is_set():
                    future.cancel()
                    return {"ok": False, "error": "工具已取消"}
                left = until - time.monotonic()
                if left <= 0:
                    raise TimeoutError
                if concurrent.futures.wait([future], timeout=min(left, 0.1)).done:
                    return {"ok": True, "result": future.result()}
        except TimeoutError:
            future.cancel()
            return {"ok": False, "error": f"工具 {name} 执行超时"}
        except OSError as exc:
            # 绝对路径、系统账号等详细信息不发给模型。
            return {"ok": False, "error": exc.strerror or (str(exc) if not exc.filename else "文件不可用")}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:256]}

    @staticmethod
    def _validate_arguments(spec: ToolSpec, args: dict[str, Any]) -> None:
        """仅校验当前五个内置工具实际用到的 Schema 子集。"""
        schema = spec.parameters
        if spec.name == "generate_incident_report" and "summary_data" in args:
            # 结果引用已由引擎兑换；程序内调用也可以直接传统计字典。
            if not isinstance(args.get("title"), str) or not isinstance(args["summary_data"], (dict, str)):
                raise ValueError("报告需要标题和结构化统计结果")
            if set(args) - {"title", "summary_data", "shift"}:
                raise ValueError("报告参数包含未知字段")
        elif spec.name == "generate_incident_report":
            raise ValueError("统计引用只能在所属分析回合内使用")
        else:
            if any(name not in args for name in schema.get("required", [])):
                raise ValueError("缺少工具必填参数")
            if schema.get("additionalProperties") is False and set(args) - schema.get("properties", {}).keys():
                raise ValueError("工具参数包含未知字段")
        for name, rule in schema.get("properties", {}).items():
            if name not in args:
                continue
            value = args[name]
            if rule.get("type") == "string" and not isinstance(value, str):
                raise ValueError(f"{name} 必须为字符串")
            if rule.get("type") == "integer" and type(value) is not int:
                raise ValueError(f"{name} 必须为整数")

    @staticmethod
    def _parse_arguments(arguments: dict[str, Any] | str) -> dict[str, Any]:
        """把字符串形式的 JSON 参数解析成字典；不合法时抛出 ValueError。"""
        if arguments is None:
            return {}
        if isinstance(arguments, dict):
            return arguments
        if isinstance(arguments, str):
            text = arguments.strip()
            if not text:
                return {}
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError(f"工具参数 JSON 解析失败: {exc}") from exc
            if not isinstance(parsed, dict):
                raise ValueError(
                    f"工具参数必须是 JSON 对象, 实际为 {type(parsed).__name__}"
                )
            return parsed
        raise ValueError(
            f"工具参数必须是 JSON 对象或字符串, 实际为 {type(arguments).__name__}"
        )


def kwargs_handler(func: Callable[..., Any]) -> Callable[[dict[str, Any]], Any]:
    """把按关键字参数定义的函数适配成接收单个参数字典的 handler。"""

    def handler(arguments: dict[str, Any]) -> Any:
        if not isinstance(arguments, dict):
            raise TypeError("工具参数必须是字典")
        return func(**arguments)

    return handler


def build_default_registry(allowed_roots: list[str | Path]) -> ToolRegistry:
    """构建默认工具注册表，注册 5 个安全/运维工具。"""
    from .local_ops import build_local_ops_tool_specs
    from .security_logs import build_security_tool_specs

    roots = [safe_root(Path(root)) for root in allowed_roots or []]
    registry = ToolRegistry()
    for spec in build_security_tool_specs(roots):
        registry.register(spec)
    for spec in build_local_ops_tool_specs(roots):
        registry.register(spec)
    return registry
