"""安全告警解析与事件报告生成工具。

全部为只读操作：仅读取 `allowed_roots` 内的告警文件，报告生成只做字符串拼接。
"""

from __future__ import annotations

import csv
import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from . import ToolSpec, display_path, kwargs_handler, resolve_allowed_path

# 视为“已闭环”的状态取值（大小写不敏感）
CLOSED_STATUSES = {"已闭环", "已修复", "closed", "resolved"}

# 判定为违规外联的告警类型关键字
OUTBOUND_KEYWORDS = ("违规外联", "外联违规", "outbound")

# CSV/JSONL 中可能出现的字段别名，统一映射到内部字段名
FIELD_ALIASES = {
    "timestamp": ("timestamp", "time", "date", "occur_time", "发生时间", "时间"),
    "host": ("host", "hostname", "computer", "主机", "主机名"),
    "ip": ("ip", "ip_address", "src_ip", "源ip", "ip地址"),
    "alert_type": ("alert_type", "type", "event_type", "告警类型", "类型"),
    "severity": ("severity", "level", "risk", "严重程度", "级别"),
    "status": ("status", "state", "处理状态", "状态"),
    "detail": ("detail", "details", "description", "message", "详情", "描述"),
    "virus_name": ("virus_name", "virus", "threat_name", "病毒名称", "病毒名"),
    "action_result": ("action_result", "action", "result", "处置结果", "处理结果"),
    "source_path": ("source_path", "path", "file_path", "源路径", "文件路径"),
}


def _pick(record: dict[str, Any], field: str, default: str = "") -> str:
    """从记录中按别名提取字段值，返回去空白后的字符串。"""
    lowered = {str(k).strip().lower(): v for k, v in record.items() if k is not None}
    for alias in FIELD_ALIASES.get(field, (field,)):
        value = lowered.get(alias.lower())
        if value is not None and str(value).strip() != "":
            return str(value).strip()
    return default


def _normalize_alert(record: dict[str, Any]) -> dict[str, Any]:
    """把原始记录规整为统一字段结构。"""
    alert_type = _pick(record, "alert_type") or "未知类型"
    severity = _pick(record, "severity") or "未知"
    status = _pick(record, "status") or "未知"
    detail = _pick(record, "detail")
    virus_name = _pick(record, "virus_name")
    action_result = _pick(record, "action_result")
    source_path = _pick(record, "source_path")

    extra_bits = [
        part
        for part in (
            f"病毒: {virus_name}" if virus_name else "",
            f"处置: {action_result}" if action_result else "",
            f"路径: {source_path}" if source_path else "",
        )
        if part
    ]
    if extra_bits:
        detail = "；".join([detail, *extra_bits]) if detail else "；".join(extra_bits)

    return {
        "timestamp": _pick(record, "timestamp"),
        "host": _pick(record, "host") or "未知主机",
        "ip": _pick(record, "ip"),
        "alert_type": alert_type,
        "severity": severity,
        "status": status,
        "detail": detail,
    }


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    """逐行解析 JSONL，跳过空行与无法解析的行。"""
    records: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
        for line in handle:
            text = line.strip()
            if not text:
                continue
            try:
                item = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                records.append(item)
    return records


def _read_csv(path: Path) -> list[dict[str, Any]]:
    """用 csv.DictReader 解析 CSV，兼容 UTF-8 与 UTF-8-SIG。"""
    records: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            if not row:
                continue
            cleaned = {
                str(k).strip(): v
                for k, v in row.items()
                if k is not None and str(k).strip() != ""
            }
            if any(str(v).strip() for v in cleaned.values() if v is not None):
                records.append(cleaned)
    return records


def _is_outbound_violation(alert: dict[str, Any]) -> bool:
    """判断告警是否属于违规外联。"""
    haystack = " ".join(
        str(alert.get(key, "")) for key in ("alert_type", "detail", "source_path")
    ).lower()
    return any(keyword.lower() in haystack for keyword in OUTBOUND_KEYWORDS)


def _is_open(alert: dict[str, Any]) -> bool:
    """判断告警是否仍未闭环。"""
    status = str(alert.get("status", "")).strip()
    return status.lower() not in CLOSED_STATUSES


def _summarize(alerts: list[dict[str, Any]]) -> dict[str, Any]:
    """统计告警的类型/级别/状态分布、Top 主机、违规外联与未闭环清单。"""
    by_type = Counter(alert["alert_type"] for alert in alerts)
    by_severity = Counter(alert["severity"] for alert in alerts)
    by_status = Counter(alert["status"] for alert in alerts)
    host_counter = Counter(alert["host"] for alert in alerts)

    top_hosts = [
        {"host": host, "count": count}
        for host, count in host_counter.most_common(5)
    ]
    return {
        "total_alerts": len(alerts),
        "by_type": dict(by_type.most_common()),
        "by_severity": dict(by_severity.most_common()),
        "by_status": dict(by_status.most_common()),
        "top_hosts": top_hosts,
        "outbound_violations": [a for a in alerts if _is_outbound_violation(a)],
        "open_alerts": [a for a in alerts if _is_open(a)],
    }


def make_parse_security_alerts(allowed_roots: list[Path]):
    """构造绑定 allowed_roots 的 parse_security_alerts 工具函数。"""

    def parse_security_alerts(file_path: str) -> dict[str, Any]:
        """解析 JSONL/CSV 安全告警文件并输出结构化统计。"""
        resolved = resolve_allowed_path(file_path, allowed_roots)
        if not resolved.is_file():
            raise FileNotFoundError(f"告警文件不存在: {file_path}")

        suffix = resolved.suffix.lower()
        if suffix == ".jsonl":
            records = _read_jsonl(resolved)
        elif suffix == ".csv":
            records = _read_csv(resolved)
        elif suffix in {".json", ".ndjson"}:
            records = _read_jsonl(resolved)
        else:
            raise ValueError(
                f"不支持的文件类型: {suffix or '(无扩展名)'}, 仅支持 .jsonl 与 .csv"
            )

        alerts = [_normalize_alert(record) for record in records]
        summary: dict[str, Any] = {
            "file": display_path(resolved, allowed_roots),
        }
        summary.update(_summarize(alerts))
        return summary

    return parse_security_alerts


def _coerce_summary_data(summary_data: Any) -> dict[str, Any]:
    """把模型可能传入的字符串化 JSON 统一成字典。"""
    if isinstance(summary_data, dict):
        return summary_data
    if isinstance(summary_data, str):
        text = summary_data.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            return {"原始内容": text, "解析提示": f"JSON 解析失败: {exc}"}
        if isinstance(parsed, dict):
            return parsed
        return {"原始内容": parsed}
    if summary_data is None:
        return {}
    return {"原始内容": summary_data}


def _render_value(value: Any, indent: str = "") -> list[str]:
    """把嵌套结构渲染成 Markdown 列表行。"""
    lines: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, (dict, list)) and item:
                lines.append(f"{indent}- **{key}**:")
                lines.extend(_render_value(item, indent + "  "))
            else:
                lines.append(f"{indent}- **{key}**: {_render_scalar(item)}")
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                pairs = "，".join(f"{k}: {_render_scalar(v)}" for k, v in item.items())
                lines.append(f"{indent}- {pairs}")
            elif isinstance(item, list):
                lines.append(f"{indent}- {_render_scalar(item)}")
            else:
                lines.append(f"{indent}- {_render_scalar(item)}")
    else:
        lines.append(f"{indent}- {_render_scalar(value)}")
    return lines


def _render_scalar(value: Any) -> str:
    """把标量渲染为单行文本。"""
    if value is None:
        return "无"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (dict, list)):
        if not value:
            return "无"
        return json.dumps(value, ensure_ascii=False)
    text = str(value).strip()
    return text if text else "无"


def generate_incident_report(
    title: str, summary_data: dict | str, shift: str = "白班"
) -> dict[str, Any]:
    """把统计结果格式化为 Markdown 事件/值班报告，不写磁盘。"""
    generated_at = datetime.now()
    safe_title = str(title).strip() if title is not None else ""
    safe_title = safe_title or "安全事件报告"
    safe_shift = str(shift).strip() if shift is not None else ""
    safe_shift = safe_shift or "白班"
    data = _coerce_summary_data(summary_data)

    lines: list[str] = [
        f"# {safe_title}",
        "",
        f"- **班组**: {safe_shift}",
        f"- **生成时间**: {generated_at.strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "## 一、概况",
        "",
    ]

    highlights: list[str] = []
    total = data.get("total_alerts")
    if isinstance(total, (int, float)):
        highlights.append(f"告警总数：{int(total)} 条")
    for key, label in (("by_severity", "按级别"), ("by_status", "按状态"), ("by_type", "按类型")):
        section = data.get(key)
        if isinstance(section, dict) and section:
            detail = "，".join(f"{k} {v}" for k, v in section.items())
            highlights.append(f"{label}：{detail}")
    top_hosts = data.get("top_hosts")
    if isinstance(top_hosts, list) and top_hosts:
        hosts = "，".join(
            f"{item.get('host', '未知')}({item.get('count', 0)})"
            if isinstance(item, dict)
            else str(item)
            for item in top_hosts
        )
        highlights.append(f"重点主机：{hosts}")
    for key, label in (
        ("outbound_violations", "违规外联"),
        ("open_alerts", "未闭环告警"),
    ):
        section = data.get(key)
        if isinstance(section, list):
            highlights.append(f"{label}：{len(section)} 条")

    if highlights:
        lines.extend(f"- {item}" for item in highlights)
    else:
        lines.append("- 暂无统计数据")
    lines.append("")

    lines.extend(["## 二、明细统计", ""])
    remaining = {
        key: value
        for key, value in data.items()
        if key
        not in {
            "total_alerts",
            "by_severity",
            "by_status",
            "by_type",
            "top_hosts",
            "outbound_violations",
            "open_alerts",
        }
    }
    if remaining:
        lines.extend(_render_value(remaining))
    else:
        lines.append("- 无附加统计项")
    lines.append("")

    lines.extend(["## 三、违规外联清单", ""])
    outbound = data.get("outbound_violations")
    if isinstance(outbound, list) and outbound:
        lines.extend(_render_value(outbound))
    else:
        lines.append("- 本时段未发现违规外联")
    lines.append("")

    lines.extend(["## 四、未闭环告警与处置建议", ""])
    open_alerts = data.get("open_alerts")
    if isinstance(open_alerts, list) and open_alerts:
        lines.extend(_render_value(open_alerts))
        lines.extend(
            [
                "",
                "**处置建议**：",
                "",
                "1. 对未闭环告警逐条确认责任人，并在当班内完成初步定位。",
                "2. 违规外联类告警优先断网隔离，保留现场证据后再恢复。",
                "3. 病毒木马类告警确认查杀结果，必要时执行全盘扫描。",
                "4. 交班前复核所有处理中告警的进展，未完成的须在交班说明中标注。",
            ]
        )
    else:
        lines.append("- 本时段告警均已闭环")
    lines.append("")

    return {
        "markdown": "\n".join(lines).strip() + "\n",
        "generated_at": generated_at.isoformat(timespec="seconds"),
    }


def build_security_tool_specs(allowed_roots: list[Path]) -> list[ToolSpec]:
    """构造安全类工具规格列表（绑定 allowed_roots）。"""
    parse_handler = make_parse_security_alerts(allowed_roots)
    return [
        ToolSpec(
            name="parse_security_alerts",
            description=(
                "解析安全告警文件（.jsonl 或 .csv），输出告警总数、按类型/级别/状态分布、"
                "Top5 主机、违规外联清单与未闭环告警清单。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "告警文件路径，需位于允许访问的根目录内，支持 .jsonl 与 .csv。",
                    }
                },
                "required": ["file_path"],
                "additionalProperties": False,
            },
            handler=kwargs_handler(parse_handler),
        ),
        ToolSpec(
            name="generate_incident_report",
            description=(
                "把告警统计结果格式化为 Markdown 事件/值班报告，"
                "包含概况、明细统计、违规外联清单与未闭环处置建议。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "报告标题。"},
                    "summary_data": {
                        "type": "object",
                        "description": "统计结果字典（也可传入 JSON 字符串）。",
                    },
                    "shift": {
                        "type": "string",
                        "description": "值班班次，如 白班 / 夜班，默认 白班。",
                    },
                },
                "required": ["title", "summary_data"],
                "additionalProperties": False,
            },
            handler=kwargs_handler(generate_incident_report),
        ),
    ]
