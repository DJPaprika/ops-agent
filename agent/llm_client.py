"""LLM 客户端模块。

仅依赖 Python 标准库，通过 OpenAI 兼容的 HTTP 接口与本地模型服务通信，
并兼容部分模型把工具调用写成 ``<tool_call>`` 文本、把思维链写成 ``<think>`` 标签的情况。
"""

from __future__ import annotations

import http.client
import io
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import urlsplit

# 匹配 <think>...</think> 思维链块，支持跨行
_THINK_PATTERN = re.compile(r"<think>(.*?)</think>", re.IGNORECASE | re.DOTALL)
# 匹配 <tool_call>...</tool_call> 文本工具调用块，支持跨行
_TOOL_CALL_PATTERN = re.compile(r"<tool_call>(.*?)</tool_call>", re.IGNORECASE | re.DOTALL)


class ModelServiceError(RuntimeError):
    """只包含本地构造的脱敏提示，可直接用于前端错误帧。"""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _contains_secret(obj: Any, secret: str) -> bool:
    """迭代检查解码后的字符串值与字典键，避免 JSON 转义绕过密钥回显拦截。"""
    if not secret:
        return False
    stack: list[Any] = [obj]
    while stack:
        current = stack.pop()
        if isinstance(current, str):
            if secret in current:
                return True
        elif isinstance(current, dict):
            for key, value in current.items():
                if isinstance(key, str) and secret in key:
                    return True
                if isinstance(value, (str, dict, list, tuple)):
                    stack.append(value)
        elif isinstance(current, (list, tuple)):
            for item in current:
                if isinstance(item, (str, dict, list, tuple)):
                    stack.append(item)
    return False


class _ResponseReader(io.RawIOBase):
    """短周期检查取消状态。底层套接字由 HTTPResponse 原有的文件对象持有。"""

    def __init__(self, sock, owner, deadline: float, stop: threading.Event | None):
        self.sock = sock
        self.owner = owner
        self.deadline = deadline
        self.stop = stop
        sock.settimeout(min(0.25, max(0.001, deadline - time.monotonic())))

    def readable(self):
        return True

    def readinto(self, buf):
        while time.monotonic() < self.deadline and not (self.stop and self.stop.is_set()):
            try:
                return self.sock.recv_into(buf)
            except TimeoutError:
                continue
        raise TimeoutError

    def close(self):
        # 代理 CONNECT 响应关闭后恢复剩余请求超时，避免后续 TLS 握手继承 0.25s。
        try:
            remaining = self.deadline - time.monotonic()
            self.sock.settimeout(max(0.001, remaining))
        except OSError:
            pass
        self.owner.close()
        super().close()


def _open_url(request: urllib.request.Request, *, timeout: float):
    # 仅替换响应的读取层，保留 urllib 的标准代理、TLS 证书验证与 HTTP 解析。
    class Response(http.client.HTTPResponse):
        def __init__(self, sock, *args, **kwargs):
            super().__init__(sock, *args, **kwargs)
            self.fp = io.BufferedReader(_ResponseReader(sock, self.fp, request.deadline, request.stop))

    class Http(urllib.request.HTTPHandler):
        def http_open(self, req):
            class Connection(http.client.HTTPConnection):
                response_class = Response
            return self.do_open(Connection, req)

    class Https(urllib.request.HTTPSHandler):
        def https_open(self, req):
            class Connection(http.client.HTTPSConnection):
                response_class = Response

                def _tunnel(self):
                    super()._tunnel()
                    if self.sock is not None:
                        if request.stop and request.stop.is_set():
                            raise TimeoutError
                        remaining = request.deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError
                        self.sock.settimeout(remaining)

            return self.do_open(Connection, req, context=self._context)

    handlers = [_NoRedirect(), Http(), Https()]
    if urlsplit(request.full_url).hostname in {"127.0.0.1", "localhost", "::1"}:
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers).open(request, timeout=timeout)


@dataclass(frozen=True)
class LLMConfig:
    """模型服务的连接配置（支持本地 llama.cpp 与公司网关 / OpenAI 兼容 API）。"""

    base_url: str = "http://127.0.0.1:8080/v1"
    api_key: str = field(default="local", repr=False)
    model: str = "Qwen3.5-9B"
    temperature: float = 0.2
    timeout_seconds: float = 120.0
    provider: str = "local"

    def __post_init__(self) -> None:
        # 初始化、热切换和单轮覆盖超时使用同一入口，避免传入未校验的配置快照。
        if not all(isinstance(v, str) for v in (self.provider, self.base_url, self.api_key, self.model)):
            raise ValueError("配置字段类型错误")
        if any(type(v) not in (int, float) for v in (self.temperature, self.timeout_seconds)):
            raise ValueError("温度和超时必须是有效数字")
        if self.provider not in ("local", "gateway"):
            raise ValueError("provider 仅支持 local / gateway")
        base = self.base_url.strip().rstrip("/")
        try:
            endpoint = urlsplit(base)
            port = endpoint.port
        except ValueError:
            raise ValueError("模型地址格式错误") from None
        if (not endpoint.hostname or endpoint.username is not None or endpoint.password is not None
                or "?" in base or "#" in base or "\\" in base or not base.isascii()
                or not base.isprintable() or " " in base or "%" in endpoint.netloc or port == 0):
            raise ValueError("模型地址不能带凭据、查询参数或片段")
        key = self.api_key.strip()
        if self.provider == "local":
            if (endpoint.scheme not in {"http", "https"} or
                    endpoint.hostname not in {"127.0.0.1", "localhost", "::1"}):
                raise ValueError("本地模型仅允许环回地址")
            key = "local"
        else:
            trusted = {s.strip().lower() for s in os.getenv("OPS_AGENT_GATEWAY_HOSTS", "").split(",") if s.strip()}
            if endpoint.scheme != "https" or (trusted and endpoint.hostname not in trusted):
                raise ValueError("请使用允许的 HTTPS 公司网关")
            if not key or key == "local" or not key.isascii() or not key.isprintable() or " " in key:
                raise ValueError("请为网关输入有效的独立 API Key")
        if not self.model.strip() or len(self.model) > 256 or not self.model.isprintable():
            raise ValueError("模型名称无效")
        if not 0 <= self.temperature <= 2:
            raise ValueError("temperature 必须在 0 到 2 之间")
        if not 0 < self.timeout_seconds <= 600:
            raise ValueError("超时必须大于 0 且不超过 600 秒")
        if self.provider == "gateway" and (key in base or key in self.model):
            raise ValueError("不能将网关密钥放入公开地址或模型名")
        object.__setattr__(self, "base_url", base)
        object.__setattr__(self, "api_key", key)
        object.__setattr__(self, "model", self.model.strip())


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
    """面向 OpenAI 兼容接口的轻量客户端，支持运行时线程安全切换模型/网关。"""

    def __init__(self, config: LLMConfig):
        self._lock = threading.Lock()
        self._update_lock = threading.Lock()
        self.config = config
        # 重启后旧页面仍可能持有管理令牌。随机起点避免复用旧版本，并为 JS 安全整数留出递增空间。
        self._config_version = secrets.randbits(48) + 1

    # ------------------------------------------------------------------
    # 配置快照、脱敏与热切换
    # ------------------------------------------------------------------
    @staticmethod
    def mask_api_key(api_key: str) -> str:
        """脱敏展示 API Key，绝不向前端或日志泄露完整明文。"""
        if not api_key:
            return ""
        if api_key == "local":
            return "local"
        if len(api_key) <= 8:
            return "***"
        return f"{api_key[:3]}***{api_key[-4:]}"

    def _snapshot_config(self) -> LLMConfig:
        with self._lock:
            return self.config  # 冻结对象，整轮复用同一份配置

    def get_config_version(self) -> int:
        with self._lock:
            return self._config_version

    def snapshot_with_version(self) -> tuple[LLMConfig, int]:
        with self._lock:
            return self.config, self._config_version

    def get_public_config(self) -> dict[str, Any]:
        cfg, version = self.snapshot_with_version()
        return {
            "provider": cfg.provider, "base_url": cfg.base_url, "model": cfg.model,
            "temperature": cfg.temperature, "timeout_seconds": cfg.timeout_seconds,
            "has_api_key": bool(cfg.api_key and cfg.api_key != "local"),
            "api_key_masked": self.mask_api_key(cfg.api_key),
            "config_version": version,
        }

    def _candidate(self, *, provider=None, base_url=None, api_key=None, model=None,
                   temperature=None, timeout_seconds=None) -> LLMConfig:
        current = self._snapshot_config()
        if any(x is not None and not isinstance(x, str) for x in (provider, base_url, api_key, model)):
            raise ValueError("配置字段类型错误")
        mode = current.provider if provider is None else provider.strip().lower()
        base = current.base_url if base_url is None else base_url.strip().rstrip("/")
        key = (api_key or "").strip()
        if not key and (mode, base) == (current.provider, current.base_url):
            key = current.api_key
        if isinstance(temperature, bool) or isinstance(timeout_seconds, bool):
            raise ValueError("温度和超时必须是有效数字")
        try:
            temp = current.temperature if temperature is None else float(temperature)
            timeout = current.timeout_seconds if timeout_seconds is None else float(timeout_seconds)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("温度和超时必须是有效数字") from None
        return LLMConfig(
            provider=mode, base_url=base, api_key=key, model=current.model if model is None else model,
            temperature=temp, timeout_seconds=timeout,
        )

    def update_config(self, **changes) -> dict[str, Any]:
        """仅供程序内直接替换。控制台使用 configure_checked 先验证再发布。"""
        with self._update_lock:
            candidate = self._candidate(**changes)
            with self._lock:
                self.config = candidate
                self._config_version += 1
            return self.get_public_config()

    def configure_checked(self, **changes) -> dict[str, Any]:
        with self._update_lock:
            candidate = self._candidate(**changes)
            health = self.health_check(cfg=candidate)
            if health.get("ok"):
                with self._lock:
                    self.config = candidate
                    self._config_version += 1
            return {"ok": bool(health.get("ok")), "config": self.get_public_config(), "health": health}

    @staticmethod
    def _build_endpoint(base_url: str, path: str) -> str:
        return f"{base_url.rstrip('/')}/{path.lstrip('/')}"

    def _endpoint(self, path: str) -> str:
        """拼接接口地址，避免 base_url 末尾斜杠造成重复。"""
        cfg = self._snapshot_config()
        return self._build_endpoint(cfg.base_url, path)

    def _request_json(
        self,
        url: str,
        payload: dict[str, Any] | None = None,
        method: str = "GET",
        *,
        cfg: LLMConfig | None = None,
        stop: threading.Event | None = None,
    ) -> dict[str, Any]:
        """发起 HTTP 请求并解析 JSON 响应，失败时抛出 RuntimeError。"""
        active = cfg or self._snapshot_config()
        data = None if payload is None else json.dumps(
            payload, ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        if active.provider == "gateway":
            if url not in {self._build_endpoint(active.base_url, p) for p in ("models", "chat/completions")}:
                raise ModelServiceError("模型请求与当前网关地址不匹配")
            request.add_unredirected_header("Authorization", f"Bearer {active.api_key}")
        limit = 2 * 1024 * 1024
        request.deadline = time.monotonic() + active.timeout_seconds
        request.stop = stop
        try:
            with _open_url(request, timeout=active.timeout_seconds) as response:
                body = response.read(limit + 1)
                remaining = getattr(response, "length", None)
                if isinstance(remaining, int) and remaining > 0 and len(body) <= limit:
                    raise ModelServiceError("模型响应正文不完整")
        except urllib.error.HTTPError as exc:
            exc.close()
            err = ModelServiceError(f"模型服务返回 HTTP {exc.code}")
            err.status_code = exc.code  # type: ignore[attr-defined]
            raise err from None
        except TimeoutError:
            raise ModelServiceError("模型请求超时") from None
        except (OSError, ValueError, http.client.HTTPException):
            raise ModelServiceError("模型请求失败，请检查地址、证书及网络") from None
        if time.monotonic() > request.deadline:
            raise ModelServiceError("模型请求超时")
        if len(body) > limit:
            raise ModelServiceError("模型响应超过 2 MiB 上限")
        try:
            # 避免网关异常回显凭据进入 SSE、历史记录或错误日志。
            text = body.decode("utf-8")
            if active.provider == "gateway" and active.api_key in text:
                raise ModelServiceError("模型响应包含敏感信息，已阻止返回")
            parsed = json.loads(text)
            if active.provider == "gateway" and _contains_secret(parsed, active.api_key):
                raise ModelServiceError("模型响应包含敏感信息，已阻止返回")
            normalized = json.dumps(parsed, ensure_ascii=False, allow_nan=False)
            normalized.encode("utf-8")
            if active.provider == "gateway" and active.api_key in normalized:
                raise ModelServiceError("模型响应包含敏感信息，已阻止返回")
        except (ValueError, RecursionError):
            raise ModelServiceError("模型服务未返回有效 JSON") from None
        if not isinstance(parsed, dict):
            raise ModelServiceError("模型响应结构错误")
        return parsed

    def health_check(self, *, cfg: LLMConfig | None = None) -> dict[str, Any]:
        """探测模型服务是否可用，并返回可用模型列表。"""
        checking_current = cfg is None
        current_version: int | None = None
        if checking_current:
            cfg, current_version = self.snapshot_with_version()
        cfg = replace(cfg, timeout_seconds=min(cfg.timeout_seconds, 4.0))
        base_url = cfg.base_url
        version_extra = {"config_version": current_version} if checking_current else {}
        try:
            data = self._request_json(self._build_endpoint(base_url, "models"), cfg=cfg)
        except RuntimeError as exc:
            status_code = getattr(exc, "status_code", None)
            if cfg.provider == "gateway" and status_code in (404, 405):
                return {
                    "ok": True,
                    "models": [cfg.model],
                    "base_url": base_url,
                    "provider": cfg.provider,
                    "model": cfg.model,
                    "verified": False,
                    "note": "网关未开放模型列表，对话能力尚未验证",
                    **version_extra,
                }
            if status_code in (401, 403):
                return {
                    "ok": False,
                    "error": f"API Key 鉴权失败（HTTP {status_code}），请检查网关 Key 与权限",
                    "base_url": base_url,
                    "provider": cfg.provider,
                    "model": cfg.model,
                    **version_extra,
                }
            return {
                "ok": False,
                "error": f"模型探测失败（HTTP {status_code}）" if status_code else "模型探测失败，请检查网络与服务",
                "base_url": base_url,
                "provider": cfg.provider,
                "model": cfg.model,
                **version_extra,
            }

        models: list[str] = []
        items = data.get("data")
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict):
                model_id = item.get("id")
                if isinstance(model_id, str) and model_id:
                    models.append(model_id)
            elif isinstance(item, str):
                models.append(item)
        return {
            "ok": bool(models),
            "verified": cfg.model in models,
            "note": "" if cfg.model in models else "配置的模型不在目录中，请确认模型别名",
            "error": "" if models else "模型列表为空",
            "models": models[:50],
            "base_url": base_url,
            "provider": cfg.provider,
            "model": cfg.model,
            **version_extra,
        }

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *, cfg: LLMConfig | None = None, stop: threading.Event | None = None,
    ) -> LLMResponse:
        """发起一次对话补全请求，并解析出正文、思维链与工具调用。"""
        cfg = cfg or self._snapshot_config()
        payload: dict[str, Any] = {
            "model": cfg.model,
            "messages": messages,
            "temperature": cfg.temperature,
            "stream": False,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"

        data = self._request_json(
            self._build_endpoint(cfg.base_url, "chat/completions"),
            payload=payload,
            method="POST",
            cfg=cfg,
            stop=stop,
        )

        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ModelServiceError("LLM 返回缺少 choices 字段")
        first_choice = choices[0]
        if not isinstance(first_choice, dict):
            raise ModelServiceError("LLM 返回的 choices[0] 结构异常")
        if first_choice.get("finish_reason") in ("length", "content_filter"):
            raise ModelServiceError("模型回复不完整，已停止本轮，请缩短上下文或检查网关限制")
        message = first_choice.get("message")
        if not isinstance(message, dict):
            raise ModelServiceError("LLM 返回的 choices[0].message 结构异常")

        raw_content = message.get("content") or ""
        if isinstance(raw_content, list):
            if any(not isinstance(part, dict) or not isinstance(part.get("text"), str)
                   for part in raw_content):
                raise ModelServiceError("不支持的模型回复内容")
            raw_content = "\n".join(part["text"] for part in raw_content)
        if not isinstance(raw_content, str) or len(raw_content) > 65536:
            raise ModelServiceError("模型正文格式异常或过长，请缩小分析范围")
        lower = raw_content.lower()
        if lower.count("<think>") > 32 or lower.count("<tool_call>") > 32:
            raise ModelServiceError("模型回复标签数量异常")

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
        if native_calls and (not isinstance(native_calls, list) or len(native_calls) > 32):
            raise ModelServiceError("模型工具调用列表格式或数量异常")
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
            fallback, remaining = parse_fallback_tool_calls(content)
            if fallback and not remaining:
                tool_calls, content = fallback, ""

        # 网关可能将工具参数再次编码为 JSON 字符串，必须在解包后复查。
        for call in tool_calls:
            if len(call.id) > 256 or len(call.name) > 128:
                raise ModelServiceError("模型工具标识过长")
            try:
                args = json.dumps(call.arguments, ensure_ascii=False, allow_nan=False)
                args.encode("utf-8")
            except (ValueError, RecursionError):
                raise ModelServiceError("工具参数包含无效的 JSON 数据") from None
            if cfg.provider == "gateway" and any(
                _contains_secret(v, cfg.api_key) for v in (call.id, call.name, call.arguments)
            ):
                raise ModelServiceError("工具参数包含敏感信息，已阻止执行")
        if cfg.provider == "gateway" and (
            _contains_secret(content, cfg.api_key) or _contains_secret(reasoning, cfg.api_key)
        ):
            raise ModelServiceError("模型回复包含敏感信息，已阻止返回")
        return LLMResponse(
            content=content.strip(),
            reasoning=reasoning.strip(),
            tool_calls=tool_calls,
            raw=data,
        )
