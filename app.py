"""OpsAgent 启动入口：加载配置、装配依赖并启动 Web 服务。"""

from __future__ import annotations

import argparse
import os
import sys
import tomllib
from pathlib import Path
from typing import Any

from agent import AgentEngine, AlertIngestor, IngestConfig, LLMClient, LLMConfig, SessionStore
from agent.tools import build_default_registry
from web import create_server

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
    return (PROJECT_ROOT / candidate).resolve()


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
    target_resolved = target.resolve()
    for root in roots:
        root_resolved = root.resolve()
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

    db_path = resolve_path(server_section.get("db_path", "logs/ops_agent.db"))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    store = SessionStore(db_path)

    allowed_roots = [resolve_path(item) for item in agent_section.get("allowed_roots", ["sample_data", "logs"])]
    target_dir = resolve_path(ingest_section.get("target_dir", "logs/ingested"))
    if not _is_under_any_root(target_dir, allowed_roots):
        allowed_roots.append(target_dir)
    for root in allowed_roots:
        root.mkdir(parents=True, exist_ok=True)
    target_dir.mkdir(parents=True, exist_ok=True)

    ingest_token = os.environ.get("OPS_AGENT_INGEST_TOKEN")
    if ingest_token is None:
        ingest_token = str(ingest_section.get("token", ""))
    ingest_config = IngestConfig(
        enabled=bool(ingest_section.get("enabled", True)),
        token=ingest_token.strip(),
        target_dir=target_dir,
        max_body_bytes=int(ingest_section.get("max_body_bytes", 2 * 1024 * 1024)),
        max_batch_size=int(ingest_section.get("max_batch_size", 500)),
    )
    ingestor = AlertIngestor(ingest_config)

    registry = build_default_registry(allowed_roots)

    engine = AgentEngine(
        llm=llm,
        registry=registry,
        store=store,
        max_steps=int(agent_section.get("max_steps", 6)),
        max_obs_chars=int(agent_section.get("max_obs_chars", 4000)),
    )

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
    server = create_server(
        host,
        port,
        engine=engine,
        store=store,
        registry=registry,
        llm=llm,
        ingestor=ingestor,
        project_root=PROJECT_ROOT,
    )
    return server, host, port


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

    print(f"[信息] OpsAgent 已启动: http://{host}:{port}")
    print("[信息] 按 Ctrl+C 停止服务")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[信息] 收到中断信号，正在关闭…")
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
