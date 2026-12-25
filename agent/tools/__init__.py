"""工具注册表：定义工具规格、注册、执行与路径安全校验。

本模块仅依赖 Python 标准库，所有工具均为只读操作。
"""

from __future__ import annotations

import concurrent.futures
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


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

    def execute(self, name: str, arguments: dict[str, Any] | str) -> dict[str, Any]:
        """执行指定工具，统一返回 {"ok": bool, ...} 结构，永不向调用方抛异常。"""
        spec = self._specs.get(name)
        if spec is None:
            return {"ok": False, "error": f"未知工具: {name}"}

        try:
            args = self._parse_arguments(arguments)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            future = executor.submit(spec.handler, args)
            result = future.result(timeout=spec.timeout_seconds)
        except concurrent.futures.TimeoutError:
            future.cancel()
            return {
                "ok": False,
                "error": f"工具 {name} 执行超时(>{spec.timeout_seconds}秒)",
            }
        except Exception as exc:  # noqa: BLE001 - 工具异常需统一转成错误结构
            return {"ok": False, "error": str(exc)}
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        return {"ok": True, "result": result}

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


def resolve_allowed_path(
    file_path: str | Path, allowed_roots: list[Path]
) -> Path:
    """把路径解析为绝对路径，并校验其位于任一允许的根目录内。

    相对路径会依次尝试基于当前工作目录与各允许根目录解析；
    解析结果若逃逸出全部根目录则抛出 PermissionError。
    """
    if file_path is None or str(file_path).strip() == "":
        raise ValueError("路径不能为空")

    resolved_roots: list[Path] = []
    for root in allowed_roots or []:
        try:
            resolved_roots.append(Path(root).expanduser().resolve())
        except OSError:
            continue
    if not resolved_roots:
        raise PermissionError("未配置允许访问的根目录")

    raw = Path(str(file_path).strip()).expanduser()
    candidates: list[Path] = []
    if raw.is_absolute():
        candidates.append(raw)
    else:
        candidates.append(Path.cwd() / raw)
        candidates.extend(root / raw for root in resolved_roots)

    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        for root in resolved_roots:
            if resolved == root or resolved.is_relative_to(root):
                return resolved

    raise PermissionError(f"路径不在允许的根目录内: {file_path}")


def display_path(resolved: Path, allowed_roots: list[Path]) -> str:
    """把绝对路径转成相对某个允许根目录的展示路径。"""
    for root in allowed_roots or []:
        try:
            root_resolved = Path(root).expanduser().resolve()
        except OSError:
            continue
        if resolved == root_resolved:
            return "."
        if resolved.is_relative_to(root_resolved):
            return resolved.relative_to(root_resolved).as_posix()
    return resolved.as_posix()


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

    roots = [Path(root).expanduser() for root in allowed_roots or []]
    registry = ToolRegistry()
    for spec in build_security_tool_specs(roots):
        registry.register(spec)
    for spec in build_local_ops_tool_specs(roots):
        registry.register(spec)
    return registry
