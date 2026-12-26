"""EDR / SIEM 告警对外接入模块（Webhook Ingest）。

仅依赖 Python 标准库。负责接入鉴权、来源名消毒、告警结构解析、
安全落盘 JSONL（UTF-8）与已接入文件清单查询。
落盘目录默认位于 `logs/ingested/`，天然处于 `allowed_roots` 白名单内，
便于现有 `parse_security_alerts` 等只读工具直接分析。
"""

from __future__ import annotations

import hmac
import json
import re
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

# 只允许字母、数字、下划线与短横线，避免路径穿越或非法文件名
_SAFE_SOURCE_RE = re.compile(r"[^A-Za-z0-9_-]+")
_SOURCE_MAX_LEN = 40

# 包装对象中可能承载告警数组的外层字段名
_CONTAINER_KEYS = ("alerts", "events", "data", "records")

# 单条告警对象至少应具备的常见字段之一，防止随意 JSON 被当成告警落盘
_RECOGNIZED_ALERT_KEYS = {
    "host",
    "hostname",
    "computer",
    "ip",
    "ip_address",
    "src_ip",
    "alert_type",
    "type",
    "event_type",
    "severity",
    "level",
    "risk",
    "status",
    "state",
    "detail",
    "details",
    "description",
    "message",
    "virus_name",
    "threat_name",
    "action_result",
    "source_path",
    "主机",
    "主机名",
    "告警类型",
    "类型",
    "严重程度",
    "级别",
    "处理状态",
    "状态",
    "详情",
    "描述",
    "病毒名称",
}


@dataclass
class IngestConfig:
    """EDR / SIEM 告警接入配置。"""

    enabled: bool = True
    token: str = ""
    target_dir: Path = Path("logs/ingested")
    max_body_bytes: int = 2 * 1024 * 1024
    max_batch_size: int = 500


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _today_tag() -> str:
    return datetime.now().strftime("%Y%m%d")


def _format_display_path(target: Path, project_root: Path | None) -> str:
    """尽量返回相对项目根目录的 posix 路径，便于前端展示与工具调用。"""
    resolved = target.resolve()
    if project_root is not None:
        try:
            root_resolved = Path(project_root).resolve()
            if resolved.is_relative_to(root_resolved):
                return resolved.relative_to(root_resolved).as_posix()
        except OSError:
            pass
    return resolved.as_posix()


class AlertIngestor:
    """线程安全的告警 Webhook 接入器。"""

    def __init__(self, config: IngestConfig) -> None:
        self.config = config
        self._lock = threading.Lock()

    def verify_token(
        self,
        auth_header: str | None,
        api_key_header: str | None,
    ) -> tuple[int, str]:
        """校验接入请求鉴权头，返回 `(HTTP状态码, 提示信息)`。"""
        if not self.config.enabled:
            return 503, "告警接入接口未启用"
        expected = (self.config.token or "").strip()
        if not expected:
            return (
                403,
                "未配置接入 Token，请设置环境变量 OPS_AGENT_INGEST_TOKEN 或 config.toml 中 [ingest].token",
            )

        candidate = ""
        if isinstance(auth_header, str) and auth_header.strip():
            parts = auth_header.strip().split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "bearer":
                candidate = parts[1].strip()
        if not candidate and isinstance(api_key_header, str) and api_key_header.strip():
            candidate = api_key_header.strip()

        if not candidate or not hmac.compare_digest(candidate, expected):
            return 401, "接入鉴权失败：Token 无效或缺失"
        return 200, "ok"

    @staticmethod
    def sanitize_source(source: str | None) -> str:
        """把来源标识消毒为安全文件名片段，杜绝路径穿越。"""
        if not source or not isinstance(source, str):
            return "edr"
        cleaned = _SAFE_SOURCE_RE.sub("_", source.strip()).strip("_")
        if not cleaned:
            return "edr"
        return cleaned[:_SOURCE_MAX_LEN]

    def extract_alerts(
        self,
        payload: Any,
        source_override: str | None = None,
    ) -> tuple[str, list[dict[str, Any]]]:
        """从请求体中提取 `(安全来源名, 告警记录列表)`。

        支持三种形态：
        1. 包装字典：含 `alerts` / `events` / `data` / `records` 列表键
        2. 裸数组：`[{...}, {...}]`
        3. 单条告警字典：`{...}`（需包含至少一个常见告警字段）
        """
        raw_source: str | None = source_override
        raw_items: list[Any]

        if isinstance(payload, list):
            raw_items = payload
        elif isinstance(payload, dict):
            container_list: list[Any] | None = None
            for key in _CONTAINER_KEYS:
                value = payload.get(key)
                if isinstance(value, list):
                    container_list = value
                    break
            if container_list is not None:
                if not raw_source and isinstance(payload.get("source"), str):
                    raw_source = payload.get("source")
                raw_items = container_list
            else:
                if not raw_source and isinstance(payload.get("source"), str):
                    raw_source = payload.get("source")
                lowered_keys = {str(k).strip().lower() for k in payload.keys()}
                if not payload or not (lowered_keys & _RECOGNIZED_ALERT_KEYS):
                    raise ValueError("无法识别告警字段")
                raw_items = [payload]
        else:
            raise ValueError("请求体必须是 JSON 对象或数组")

        if not raw_items:
            raise ValueError("告警列表不能为空")
        if len(raw_items) > self.config.max_batch_size:
            raise ValueError(
                f"单批告警数量超过上限（{len(raw_items)} > {self.config.max_batch_size}）"
            )

        records: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_items, start=1):
            if not isinstance(item, dict):
                raise ValueError(f"第 {idx} 条告警不是 JSON 对象")
            records.append(dict(item))

        safe_source = self.sanitize_source(raw_source)
        return safe_source, records

    def ingest(
        self,
        payload: Any,
        source_override: str | None = None,
        project_root: Path | None = None,
    ) -> dict[str, Any]:
        """校验、补元数据并追加写入 `{target_dir}/{source}_{YYYYMMDD}.jsonl`。"""
        safe_source, records = self.extract_alerts(payload, source_override=source_override)
        now_iso = _now_iso()
        target_dir = Path(self.config.target_dir)
        target_file = target_dir / f"{safe_source}_{_today_tag()}.jsonl"

        lines: list[str] = []
        for record in records:
            enriched = dict(record)
            enriched["_ingested_at"] = now_iso
            enriched["_source"] = safe_source
            lines.append(json.dumps(enriched, ensure_ascii=False, default=str))

        with self._lock:
            target_dir.mkdir(parents=True, exist_ok=True)
            with target_file.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write("\n".join(lines) + "\n")

        return {
            "ok": True,
            "source": safe_source,
            "accepted": len(records),
            "file_path": _format_display_path(target_file, project_root),
            "ingested_at": now_iso,
        }

    def list_files(
        self,
        project_root: Path | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """按修改时间倒序列出已接入的 `.jsonl` 告警文件。"""
        target_dir = Path(self.config.target_dir)
        if not target_dir.is_dir():
            return []

        candidates: list[tuple[float, Path]] = []
        for path in target_dir.glob("*.jsonl"):
            if not path.is_file():
                continue
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            candidates.append((mtime, path))

        candidates.sort(key=lambda item: item[0], reverse=True)
        items: list[dict[str, Any]] = []
        for mtime, path in candidates[: max(limit, 0)]:
            try:
                size_bytes = path.stat().st_size
                with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
                    line_count = sum(1 for line in handle if line.strip())
            except OSError:
                continue
            items.append(
                {
                    "file_path": _format_display_path(path, project_root),
                    "name": path.name,
                    "size_bytes": size_bytes,
                    "line_count": line_count,
                    "updated_at": datetime.fromtimestamp(mtime).isoformat(timespec="seconds"),
                }
            )
        return items
