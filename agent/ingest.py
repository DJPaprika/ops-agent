"""EDR / SIEM 告警对外接入模块（Webhook Ingest）。

仅依赖 Python 标准库。负责接入鉴权、来源名消毒、告警结构解析、
安全落盘 JSONL（UTF-8）与已接入文件清单查询。
落盘目录默认位于 `logs/ingested/`，天然处于 `allowed_roots` 白名单内，
便于现有 `parse_security_alerts` 等只读工具直接分析。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .tools.file_access import append_alerts, display_path, open_allowed_text, safe_root
from .tools.security_logs import MAX_LINE_CHARS, MAX_SCAN_BYTES, validated_alert

# 只允许字母、数字、下划线与短横线，避免路径穿越或非法文件名
_SAFE_SOURCE_RE = re.compile(r"[^A-Za-z0-9_-]+")
_SOURCE_MAX_LEN = 40

# 包装对象中可能承载告警数组的外层字段名
_CONTAINER_KEYS = ("alerts", "events", "data", "records")


@dataclass
class IngestConfig:
    """EDR / SIEM 告警接入配置。"""

    enabled: bool = True
    token: str = field(default="", repr=False)
    target_dir: Path = Path("logs/ingested")
    max_body_bytes: int = 2 * 1024 * 1024
    max_batch_size: int = 500


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _today_tag() -> str:
    return datetime.now().strftime("%Y%m%d")


def _format_display_path(target: Path, project_root: Path | None) -> str:
    """与工具约定相同的目录标识，避免泄露部署路径或绑定当前工作目录。"""
    return display_path(target, [target.parent])


class AlertIngestor:
    """线程安全的告警 Webhook 接入器。"""

    def __init__(self, config: IngestConfig) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._counts: dict[Path, tuple[int, int, int]] = {}
        self._parts: dict[str, int] = {}
        token = config.token.strip()
        if token and (not token.isascii() or not token.isprintable() or " " in token
                      or token.lower().startswith(("change-me", "changeme", "replace", "<your", "your_"))):
            raise ValueError("请配置独立有效的 ASCII 接入令牌")
        if not (0 < config.max_body_bytes <= 8 * 1024 * 1024 and 0 < config.max_batch_size <= 2000):
            raise ValueError("接入限制超出范围")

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

        if not candidate or not candidate.isascii() or not hmac.compare_digest(candidate, expected):
            return 401, "接入鉴权失败：Token 无效或缺失"
        return 200, "ok"

    @staticmethod
    def sanitize_source(source: str | None) -> str:
        """把来源标识消毒为安全文件名片段，杜绝路径穿越。"""
        if not source or not isinstance(source, str):
            return "edr"
        cleaned = _SAFE_SOURCE_RE.sub("_", source.strip()).strip("_")
        if not source.isascii() or len(cleaned) > _SOURCE_MAX_LEN:
            tag = hashlib.sha256(source.encode("utf-8")).hexdigest()[:10]
            return f"{cleaned[:29] or 'edr'}_{tag}"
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
            if validated_alert(item) is None:
                raise ValueError(f"第 {idx} 条告警缺少有效业务字段，或字段类型、长度异常")
            records.append(dict(item))

        safe_source = self.sanitize_source(raw_source)
        return safe_source, records

    def _choose_part(self, directory: Path, stem: str, size: int) -> Path:
        """锁内选择当天最新分片，保证一个批次不会跨文件且不超过解析器上限。"""
        if size > MAX_SCAN_BYTES:
            raise ValueError("告警批次超过单文件分析上限")
        part = self._parts.get(stem)
        if part is None:
            # 重启后按已存在的分片续写。只匹配消毒后的来源及当日日期。
            part = max((int(p.stem.rsplit("_", 1)[1]) for p in
                        directory.glob(stem + "_[0-9][0-9][0-9][0-9].jsonl")), default=0)
        filename = f"{stem}_{part:04d}" if part else stem
        path = directory / (filename + ".jsonl")
        try:
            current = path.lstat().st_size
        except FileNotFoundError:
            current = 0
        if current + size > MAX_SCAN_BYTES:
            part += 1
            if part > 9999:
                raise ValueError("当日分片数达到上限")
            path = directory / f"{stem}_{part:04d}.jsonl"
        if len(self._parts) >= 128:
            self._parts.clear()
        self._parts[stem] = part
        return path

    def ingest(
        self,
        payload: Any,
        source_override: str | None = None,
        project_root: Path | None = None,
    ) -> dict[str, Any]:
        """校验、补元数据并追加写入 `{target_dir}/{source}_{YYYYMMDD}.jsonl`。"""
        safe_source, records = self.extract_alerts(payload, source_override=source_override)
        now_iso = _now_iso()
        target_dir = safe_root(self.config.target_dir)

        lines: list[str] = []
        for record in records:
            enriched = dict(record)
            enriched["_ingested_at"] = now_iso
            enriched["_source"] = safe_source
            line = json.dumps(enriched, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            if len(line) + 1 > MAX_LINE_CHARS:
                raise ValueError("单条告警超出日志分析器的行长限制，整批未写入")
            lines.append(line)

        body = ("\n".join(lines) + "\n").encode("utf-8")
        with self._lock:
            target_file = self._choose_part(target_dir, f"{safe_source}_{_today_tag()}", len(body))
            append_alerts(target_dir, target_file.name, body)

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
        target_dir = safe_root(self.config.target_dir)
        if not target_dir.is_dir():
            return []

        candidates: list[tuple[float, Path]] = []
        for path in target_dir.glob("*.jsonl"):
            if path.is_symlink() or not path.is_file():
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
                stat = path.stat()
                size_bytes = stat.st_size
                with self._lock:
                    cached = self._counts.get(path)
                if cached and cached[:2] == (size_bytes, stat.st_mtime_ns):
                    line_count = cached[2]
                elif size_bytes <= 8 * 1024 * 1024:
                    with open_allowed_text(path, [target_dir]) as handle:
                        # U+2028 等字符是合法的 JSON 字符串内容，不是 JSONL 记录边界。
                        line_count = sum(1 for line in handle.read(size_bytes).split("\n") if line.strip())
                    with self._lock:
                        if len(self._counts) >= 128:
                            self._counts.clear()
                        self._counts[path] = (size_bytes, stat.st_mtime_ns, line_count)
                else:
                    line_count = None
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
