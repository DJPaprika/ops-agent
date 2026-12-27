"""OpsAgent 启动入口：加载配置、装配依赖并启动 Web 服务。"""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
import tomllib
from pathlib import Path
from typing import Any

from agent import AgentEngine, AlertIngestor, IngestConfig, LLMClient, LLMConfig, SessionStore
from agent.tools import build_default_registry
from agent.tools.file_access import safe_root
from web import create_server
from web.access import validate_binding, validate_origin

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = PROJECT_ROOT / "config.toml"


def load_config(path: Path) -> dict[str, Any]:
    """读取 TOML 配置，缺失时给出明确错误。"""
    if not path.is_file():
        raise FileNotFoundError(f"未找到配置文件: {path}")
    with path.open("rb") as handle:
        return tomllib.load(handle)


def resolve_path(value: str | Path) -> Path:
    """相对路径统一相对项目根目录解析，保证从任意工作目录启动一致。"""
    candidate = Path(value)
    if candidate.is_absolute():
        return candidate
    return PROJECT_ROOT / candidate


def ensure_local_no_proxy() -> None:
    """确保环回地址不走本地全局 HTTP_PROXY（如 127.0.0.1:7890）。"""
    local_hosts = ["127.0.0.1", "localhost", "::1"]
    for key in ("NO_PROXY", "no_proxy"):
        existing = [item.strip() for item in os.environ.get(key, "").split(",") if item.strip()]
        merged = list(existing)
        for host in local_hosts:
            if host not in merged:
                merged.append(host)
        os.environ[key] = ",".join(merged)


def _is_under_any_root(target: Path, roots: list[Path]) -> bool:
    target_resolved = safe_root(target)
    for root in roots:
        root_resolved = safe_root(root)
        if target_resolved == root_resolved or target_resolved.is_relative_to(root_resolved):
            return True
    return False


def build_application(
    config: dict[str, Any],
    port_override: int | None = None,
    host_override: str | None = None,
) -> tuple[Any, str, int]:
    """按配置装配 LLM、存储、工具、告警接入与引擎，返回 (server, host, port)。"""
    ensure_local_no_proxy()
    llm_section = config.get("llm") or {}
    agent_section = config.get("agent") or {}
    ingest_section = config.get("ingest") or {}
    server_section = config.get("server") or {}

    provider = (
        os.environ.get("OPS_AGENT_LLM_PROVIDER")
        or str(llm_section.get("provider", "local"))
    ).strip().lower()
    if provider not in ("local", "gateway"):
        raise ValueError(f"不支持的 LLM provider：{provider}（仅支持 local / gateway）")

    llm_config = LLMConfig(
        provider=provider,
        base_url=(
            os.environ.get("OPS_AGENT_LLM_BASE_URL")
            or str(llm_section.get("base_url", "http://127.0.0.1:8080/v1"))
        ).strip(),
        api_key=(
            os.environ.get("OPS_AGENT_LLM_API_KEY")
            or str(llm_section.get("api_key", "local"))
        ).strip(),
        model=(
            os.environ.get("OPS_AGENT_LLM_MODEL")
            or str(llm_section.get("model", "Qwen3.5-9B"))
        ).strip(),
        temperature=float(
            os.environ.get("OPS_AGENT_LLM_TEMPERATURE")
            or llm_section.get("temperature", 0.2)
        ),
        timeout_seconds=float(
            os.environ.get("OPS_AGENT_LLM_TIMEOUT")
            or llm_section.get("timeout_seconds", 120.0)
        ),
    )
    llm = LLMClient(llm_config)

    host = str(
        host_override
        if host_override is not None
        else (os.environ.get("OPS_AGENT_HOST") or server_section.get("host", "127.0.0.1"))
    ).strip() or "127.0.0.1"
    env_port = os.environ.get("OPS_AGENT_PORT")
    if port_override is not None:
        port = int(port_override)
    elif env_port is not None and env_port.strip() != "":
        port = int(env_port)
    else:
        port = int(server_section.get("port", 8090))
    admin_token = os.environ.get("OPS_AGENT_ADMIN_TOKEN", "").strip()
    ingest_enabled = ingest_section.get("enabled", True)
    if not isinstance(ingest_enabled, bool):
        raise ValueError("ingest.enabled 必须是布尔值")
    ingest_token = ""
    if ingest_enabled:
        ingest_token = os.environ.get("OPS_AGENT_INGEST_TOKEN", str(ingest_section.get("token", ""))).strip()
    validate_binding(host, admin_token, ingest_token)
    public_origin = validate_origin(os.environ.get("OPS_AGENT_PUBLIC_ORIGIN", ""), admin_token)
    db_path = resolve_path(server_section.get("db_path", "logs/ops_agent.db"))
    target_dir = safe_root(resolve_path(ingest_section.get("target_dir", "logs/ingested")))
    roots = agent_section.get("allowed_roots", ["sample_data", "logs/ingested"])
    if not isinstance(roots, list) or not roots or not all(isinstance(s, str) and s.strip() for s in roots):
        raise ValueError("请显式配置可读的业务日志目录")
    allowed_roots = [safe_root(resolve_path(item)) for item in roots]
    if ingest_enabled and not _is_under_any_root(target_dir, allowed_roots):
        raise ValueError("接入目录必须位于显式配置的允许目录内")
    if ingest_enabled and target_dir not in allowed_roots:
        allowed_roots.append(target_dir)
    if _is_under_any_root(db_path, allowed_roots):
        raise ValueError("会话库不能位于工具白名单内，请将 logs 缩小到 logs/ingested")
    ingestor = None
    if ingest_enabled:
        ingestor = AlertIngestor(IngestConfig(
            token=ingest_token,
            target_dir=target_dir,
            max_body_bytes=int(ingest_section.get("max_body_bytes", 2 * 1024 * 1024)),
            max_batch_size=int(ingest_section.get("max_batch_size", 500)),
        ))
        target_dir.mkdir(parents=True, exist_ok=True)
    elif not target_dir.exists():
        # 关闭接入后不应为了默认配置强制创建写入目录。
        allowed_roots = [root for root in allowed_roots if root != target_dir]
    for root in allowed_roots:
        if not root.is_dir():
            raise ValueError("配置的只读日志根目录不存在")
    registry = build_default_registry(allowed_roots)
    store = SessionStore(db_path)
    try:
        engine = AgentEngine(
            llm=llm, registry=registry, store=store,
            max_steps=int(agent_section.get("max_steps", 6)),
            max_obs_chars=int(agent_section.get("max_obs_chars", 4000)),
            turn_timeout=float(agent_section.get("turn_timeout", 240)),
        )
        server = create_server(
            host, port, engine=engine, store=store, registry=registry, llm=llm,
            ingestor=ingestor, project_root=PROJECT_ROOT, admin_token=admin_token,
            public_origin=public_origin,
            max_connections=int(server_section.get("max_connections", 32)),
            max_chats=int(server_section.get("max_chats", 2)),
            io_timeout=float(server_section.get("io_timeout", 10)),
            ingest_per_minute=int(ingest_section.get("per_minute", 60)),
            ingest_bytes_per_minute=int(ingest_section.get("bytes_per_minute", 32 * 1024 * 1024)),
        )
    except BaseException:
        store.close()
        raise
    return server, host, server.server_port


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="OpsAgent 本地运维安全日志分析控制台")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="配置文件路径（默认 config.toml）")
    parser.add_argument("--host", default=None, help="覆盖配置中的监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=None, help="覆盖配置中的服务端口")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = (Path.cwd() / config_path).resolve()

    try:
        config = load_config(config_path)
    except (FileNotFoundError, tomllib.TOMLDecodeError) as exc:
        print(f"[错误] 配置加载失败: {exc}", file=sys.stderr)
        return 1

    try:
        server, host, port = build_application(
            config,
            port_override=args.port,
            host_override=args.host,
        )
    except Exception as exc:
        print(f"[错误] 初始化失败: {exc}", file=sys.stderr)
        return 1

    print(f"[信息] OpsAgent 0.2.0 已启动: http://{host}:{port}", flush=True)
    stopping = threading.Event()
    previous = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    worker = threading.Thread(target=server.serve_forever, name="ops-http")
    worker.start()
    try:
        while worker.is_alive() and not stopping.wait(0.5):
            pass
    except KeyboardInterrupt:
        stopping.set()
    finally:
        signal.signal(signal.SIGTERM, previous)
        server.shutdown()
        worker.join()
        server.server_close()
        if not server.drain():
            print("[警告] 等待分析任务退出超时，未完成回合将在下次启动时标记为失败", file=sys.stderr)
        else:
            server.store.close()
    return 0 if stopping.is_set() else 1


if __name__ == "__main__":
    raise SystemExit(main())
