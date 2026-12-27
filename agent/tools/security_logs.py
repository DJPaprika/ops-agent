"""安全告警解析与事件报告生成工具。

全部为只读操作：仅读取 `allowed_roots` 内的告警文件，报告生成只做字符串拼接。
"""

from __future__ import annotations

import csv
import json
import math
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, TextIO

from . import ToolSpec, check_cancelled, display_path, kwargs_handler, open_allowed_text, resolve_allowed_path

MAX_SCAN_BYTES = 32 * 1024 * 1024
MAX_LINE_CHARS = 256 * 1024
MAX_GROUPS = 4096
SAMPLE_LIMIT = 5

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


_KNOWN_FIELDS = {alias.lower() for aliases in FIELD_ALIASES.values() for alias in aliases}
_ALIAS_TO_FIELD = {
    alias.lower(): field
    for field, aliases in FIELD_ALIASES.items()
    for alias in aliases
}
_OUTBOUND_EVIDENCE_FIELDS = ("alert_type", "detail", "source_path")
_GROUP_FIELDS = ("alert_type", "severity", "status", "host")


def _strict_object_pairs(pairs: list[tuple[Any, Any]]) -> dict[str, Any]:
    """严格检查 JSON 对象内重复键（含已知别名键大小写归一冲突）。"""
    obj: dict[str, Any] = {}
    seen_raw: set[str] = set()
    seen_alias: set[str] = set()
    for key, value in pairs:
        if key in seen_raw:
            raise ValueError("JSON 对象存在重复键")
        seen_raw.add(key)
        norm = str(key).strip().lower()
        if norm in _KNOWN_FIELDS:
            if norm in seen_alias:
                raise ValueError("JSON 对象存在冲突别名键")
            seen_alias.add(norm)
        obj[key] = value
    return obj


def _build_alert(canonical: dict[str, str]) -> dict[str, str]:
    """按规整后的标准字段生成统一告警结构。"""
    alert_type = canonical.get("alert_type") or "未知类型"
    severity = canonical.get("severity") or "未知"
    status = canonical.get("status") or "未知"
    detail = canonical.get("detail", "")
    virus_name = canonical.get("virus_name", "")
    action_result = canonical.get("action_result", "")
    source_path = canonical.get("source_path", "")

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
        "timestamp": canonical.get("timestamp", ""),
        "host": canonical.get("host") or "未知主机",
        "ip": canonical.get("ip", ""),
        "alert_type": alert_type,
        "severity": severity,
        "status": status,
        "detail": detail,
    }


def _validate_pairs(pairs: list[tuple[Any, Any]]) -> tuple[dict[str, str], bool, bool] | None:
    """统一校验键值对冲突（同键重复、异名别名冲突）与分项证据完整性。"""
    canonical: dict[str, str] = {}
    raw_keys: set[str] = set()
    for key, value in pairs:
        name = str(key).strip().lower()
        if name not in _KNOWN_FIELDS:
            continue
        if name in raw_keys:
            return None
        raw_keys.add(name)
        if value is None:
            continue
        if type(value) not in (str, int, float) or (isinstance(value, float) and not math.isfinite(value)):
            return None
        text = str(value).strip()
        if "\ufffd" in text:
            return None
        if not text:
            continue
        field = _ALIAS_TO_FIELD[name]
        existing = canonical.get(field)
        if existing is not None and existing != text:
            return None
        canonical[field] = text
    if not (canonical.keys() - {"timestamp"}):
        return None
    has_status = bool(canonical.get("status"))
    has_outbound_evidence = any(bool(canonical.get(f)) for f in _OUTBOUND_EVIDENCE_FIELDS)
    alert = _build_alert(canonical)
    if any(len(alert[key]) > 256 for key in _GROUP_FIELDS):
        return None
    try:
        for value in alert.values():
            value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return alert, has_status, has_outbound_evidence


def validated_alert(row: dict) -> dict[str, str] | None:
    """文件和接入批次共用校验规则，避免写入成功后整份日报无法解析。"""
    checked = _validate_pairs(list(row.items()))
    return checked[0] if checked is not None else None


def _lines(handle: TextIO) -> Iterator[str]:
    scanned = 0
    while True:
        check_cancelled()
        line = handle.readline(MAX_LINE_CHARS + 1)
        if not line:
            break
        if "\x00" in line:
            raise ValueError("拒绝读取二进制文件")
        scanned += len(line.encode("utf-8"))
        if scanned > MAX_SCAN_BYTES or len(line) > MAX_LINE_CHARS:
            raise ValueError("文件或单行超过分析上限，请按时间分片后重试")
        yield line


def _rows(handle: TextIO, suffix: str) -> Iterator[dict[str, Any] | list[tuple[Any, Any]] | None]:
    lines = _lines(handle)
    if suffix == ".csv":
        reader = csv.reader(lines, strict=True)
        headers = next(reader, None)
        if headers is None:
            return
        for values in reader:
            if not values:
                continue
            if len(values) != len(headers):
                yield None
                continue
            yield list(zip(headers, values))
        return
    for line in lines:
        if not line.strip():
            continue
        try:
            item = json.loads(line, object_pairs_hook=_strict_object_pairs)
        except (ValueError, RecursionError):
            item = None
        yield item if isinstance(item, dict) else None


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


def _summarize(rows: Iterator[dict[str, Any] | list[tuple[Any, Any]] | None]) -> dict[str, Any]:
    counters: dict[str, Counter] = {key: Counter() for key in _GROUP_FIELDS}
    open_samples: list = []
    outbound_samples: list = []
    valid = invalid = opened = outbound = missing_status = missing_outbound = 0
    clipped = False
    for row in rows:
        check_cancelled()
        if isinstance(row, dict):
            checked = _validate_pairs(list(row.items()))
        elif isinstance(row, list):
            checked = _validate_pairs(row)
        else:
            checked = None
        if checked is None:
            invalid += 1
            continue
        alert, has_status, has_outbound_evidence = checked
        if not has_status:
            missing_status += 1
        if not has_outbound_evidence:
            missing_outbound += 1
        for key, counter in counters.items():
            label = alert[key]
            if label not in counter and len(counter) >= MAX_GROUPS:
                raise ValueError("分组种类过多，请缩小统计范围")
            counter[label] += 1
        valid += 1
        # 判定必须在裁剪展示值之前完成，避免遗漏长详情末尾的证据。
        is_open, is_outbound = _is_open(alert), _is_outbound_violation(alert)
        if is_open or is_outbound:
            clipped |= any(len(value) > 160 for value in alert.values())
            sample = {k: v[:160] for k, v in alert.items()}
            if is_open:
                opened += 1
                if len(open_samples) < SAMPLE_LIMIT:
                    open_samples.append(sample)
            if is_outbound:
                outbound += 1
                if len(outbound_samples) < SAMPLE_LIMIT:
                    outbound_samples.append(sample)
    return {
        "total_alerts": valid, "valid_count": valid, "invalid_count": invalid,
        "skipped_count": invalid, "open_count": opened, "outbound_count": outbound,
        "complete": invalid == 0,
        "status_complete": invalid == 0 and missing_status == 0,
        "outbound_complete": invalid == 0 and missing_outbound == 0,
        "missing_status_count": missing_status,
        "missing_outbound_evidence_count": missing_outbound,
        "truncated": clipped or max(opened, outbound) > SAMPLE_LIMIT,
        "by_type": dict(counters["alert_type"].most_common()),
        "by_severity": dict(counters["severity"].most_common()),
        "by_status": dict(counters["status"].most_common()),
        "top_hosts": [{"host": host, "count": count} for host, count in counters["host"].most_common(5)],
        "outbound_violations": outbound_samples, "open_alerts": open_samples,
    }


def make_parse_security_alerts(allowed_roots: list[Path]):
    def parse_security_alerts(file_path: str) -> dict[str, Any]:
        path = resolve_allowed_path(file_path, allowed_roots)
        suffix = path.suffix.lower()
        if suffix not in {".jsonl", ".ndjson", ".csv"}:
            raise ValueError("仅支持 .jsonl、.ndjson 或 .csv")
        with open_allowed_text(path, allowed_roots, newline="") as handle:
            try:
                summary = _summarize(_rows(handle, suffix))
            except csv.Error as exc:
                raise ValueError("CSV 结构异常，统计已中止") from exc
        return {"file": display_path(path, allowed_roots), **summary}

    return parse_security_alerts


def _coerce_summary_data(summary_data: Any) -> dict[str, Any]:
    if isinstance(summary_data, str):
        try:
            summary_data = json.loads(summary_data)
        except (ValueError, RecursionError):
            raise ValueError("统计结果不是完整 JSON") from None
    if isinstance(summary_data, dict) and "ok" in summary_data:
        if summary_data.get("ok") is not True or summary_data.get("truncated"):
            raise ValueError("工具结果失败或传输不完整，请重新解析")
        summary_data = summary_data.get("result")
    if not isinstance(summary_data, dict):
        raise ValueError("统计结果结构无效")
    return summary_data


def _count(data: dict, key: str, samples: str) -> int | None:
    """只有完整且相互一致的证据才允许输出确定性结论。"""
    total, count = data.get("total_alerts"), data.get(key)
    rows = data.get(samples)
    if (data.get("complete") is not True or data.get("invalid_count") != 0
            or any(type(data.get(k)) is not int for k in ("valid_count", "invalid_count", "skipped_count"))
            or data.get("skipped_count") != 0 or type(total) is not int or total < 0
            or data.get("valid_count") != total or type(count) is not int or not 0 <= count <= total
            or not isinstance(rows, list) or len(rows) != min(count, SAMPLE_LIMIT)
            or any(not isinstance(row, dict) or not row for row in rows)):
        return None
    if data.get("truncated") and not (data.get("open_alerts") or data.get("outbound_violations")):
        return None
    for field in ("by_status", "by_type", "by_severity"):
        dist = data.get(field)
        if (not isinstance(dist, dict) or any(type(v) is not int or v < 0 for v in dist.values())
                or sum(dist.values()) != total):
            return None
    if key == "open_count":
        if data.get("status_complete") is False:
            return None
        missing = data.get("missing_status_count")
        if type(missing) is int and missing > 0:
            return None
        actual = sum(v for k, v in data["by_status"].items() if str(k).lower() not in CLOSED_STATUSES)
        if actual != count:
            return None
    else:
        if data.get("outbound_complete") is False:
            return None
        missing = data.get("missing_outbound_evidence_count")
        if type(missing) is int and missing > 0:
            return None
        if count < sum(v for k, v in data["by_type"].items() if _is_outbound_violation({"alert_type": k})):
            return None
    return count


# 告警字段是原始数据。防止换行伪造报告章节，或在网页和外部 Markdown 中生成链接。
_MARKDOWN = str.maketrans("|[]`*<>", "｜［］｀＊＜＞")


def _render_scalar(value: Any) -> str:
    if value is None:
        return "无"
    text = "".join(char if char.isprintable() else " " for char in str(value)).strip()
    return text.translate(_MARKDOWN) or "无"


def _sample_table(samples: list) -> list[str]:
    columns = ("timestamp", "host", "ip", "alert_type", "severity", "status", "detail")
    lines = ["", "| 时间 | 主机 | IP | 告警类型 | 级别 | 状态 | 详情 |", "|" + "---|" * len(columns)]
    for sample in samples[:SAMPLE_LIMIT]:
        if isinstance(sample, dict):
            lines.append("| " + " | ".join(_render_scalar(sample.get(k)) for k in columns) + " |")
    return lines if len(lines) > 3 else []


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
        f"# {_render_scalar(safe_title)}",
        "",
        f"- **班组**: {_render_scalar(safe_shift)}",
        f"- **生成时间**: {generated_at.strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "## 一、告警概览",
        "",
    ]

    highlights: list[str] = []
    total = data.get("total_alerts")
    if type(total) is int and total >= 0:
        highlights.append(f"告警总数：{int(total)} 条")
    for key, label in (("by_severity", "按级别"), ("by_status", "按状态"), ("by_type", "按类型")):
        section = data.get(key)
        if isinstance(section, dict) and section:
            detail = "，".join(f"{_render_scalar(k)} {_render_scalar(v)}" for k, v in list(section.items())[:20])
            if len(section) > 20:
                detail += "（仅展示前 20 项）"
            highlights.append(f"{label}：{detail}")
    top_hosts = data.get("top_hosts")
    if isinstance(top_hosts, list) and top_hosts:
        hosts = "，".join(
            f"{_render_scalar(item.get('host'))}({_render_scalar(item.get('count'))})"
            if isinstance(item, dict)
            else _render_scalar(item)
            for item in top_hosts[:5]
        )
        highlights.append(f"重点主机：{hosts}")
    opened = _count(data, "open_count", "open_alerts")
    outbound = _count(data, "outbound_count", "outbound_violations")
    for label, value in (("违规外联", outbound), ("未闭环告警", opened)):
        highlights.append(f"{label}：{value} 条" if value is not None else f"{label}：数据不足，无法判断")
    lines.extend(f"- {item}" for item in highlights)
    lines.extend(["", "## 二、统计范围", ""])
    if data.get("file"):
        lines.append(f"- 数据来源：{_render_scalar(data['file'])}")
    if data.get("invalid_count"):
        lines.append(f"- 有 {_render_scalar(data['invalid_count'])} 条无效记录，以上仅统计已解析记录。")
    if type(data.get("missing_status_count")) is int and data["missing_status_count"] > 0:
        lines.append(f"- 有 {data['missing_status_count']} 条记录缺少处置状态字段，闭环结论无法确认。")
    if (type(data.get("missing_outbound_evidence_count")) is int
            and data["missing_outbound_evidence_count"] > 0):
        lines.append(
            f"- 有 {data['missing_outbound_evidence_count']} 条记录缺少告警类型与详情字段，违规外联结论无法确认。"
        )
    if data.get("truncated"):
        lines.append(f"- 明细为截取样本，每类最多展示 {SAMPLE_LIMIT} 条，数量来自全量统计。")
    if not data.get("complete"):
        lines.append("- 统计完整性未确认，请核验原始文件。")
    for title, field, count, empty in (
        ("三、违规外联清单", "outbound_violations", outbound, "本时段未发现违规外联"),
        ("四、未闭环告警与处置建议", "open_alerts", opened, "本时段告警均已闭环"),
    ):
        lines.extend(["", f"## {title}", ""])
        if count is None:
            lines.append("- 数据不完整或存在冲突，无法判断，请核查告警来源。")
        elif total == 0:
            lines.append("- 本次输入没有有效告警记录。")
        elif count == 0:
            lines.append(f"- {empty}")
        if isinstance(data.get(field), list) and data[field]:
            lines.extend(_sample_table(data[field]))
    if opened:
        lines.extend(["", "请逐条确认处置责任人、证据和进展，交班前复核未完成项。"])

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
                "解析 .jsonl、.ndjson、.csv 告警，返回本轮 result_id 和完整计数、按类型/级别/状态分布、"
                "Top5 主机、违规外联清单与未闭环告警清单。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "告警文件路径，需位于允许访问的根目录内，支持 .jsonl、.ndjson 与 .csv。",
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
                    "result_id": {
                        "type": "string",
                        "description": "本轮 parse_security_alerts 返回的 result_id，不要重写统计数据。",
                    },
                    "shift": {
                        "type": "string",
                        "description": "值班班次，如 白班 / 夜班，默认 白班。",
                    },
                },
                "required": ["title", "result_id"],
                "additionalProperties": False,
            },
            handler=kwargs_handler(generate_incident_report),
        ),
    ]
