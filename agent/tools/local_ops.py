"""本地系统与文件巡检工具（严格只读）。

仅读取 `allowed_roots` 内的文件，系统信息通过标准库与只读 PowerShell 查询获取。
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from . import ToolSpec, check_cancelled, display_path, kwargs_handler, resolve_allowed_path
from .file_access import LOG_TYPES, is_link, open_allowed_binary, open_allowed_text

# 内容检索时跳过的目录名
SKIP_DIRS = {
    ".git",
    ".svn",
    ".hg",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    "node_modules",
    ".venv",
    "venv",
    ".idea",
    ".vscode",
}

# 内容检索的单文件大小上限（1 MB）
MAX_CONTENT_BYTES = 1024 * 1024

MAX_SCAN_BYTES = 32 * 1024 * 1024
MAX_SCAN_FILES = 2000
MAX_TAIL_BYTES = 256 * 1024
MAX_TAIL_LINE = 4096

SNIPPET_LIMIT = 200


def _is_hidden(path: Path) -> bool:
    """判断文件或目录是否为隐藏项。"""
    name = path.name
    if name.startswith("."):
        return True
    if sys.platform == "win32":
        try:
            attrs = path.stat().st_file_attributes  # type: ignore[attr-defined]
        except (OSError, AttributeError):
            return False
        return bool(attrs & 0x2)  # FILE_ATTRIBUTE_HIDDEN
    return False


def _truncate(text: str, limit: int = SNIPPET_LIMIT) -> str:
    """裁剪过长文本，保留可读前缀。"""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _run_powershell(script: str, timeout: float = 5.0) -> str | None:
    """执行只读 PowerShell 查询；失败或超时返回 None。"""
    executable = shutil.which("powershell") or shutil.which("pwsh")
    if not executable:
        return None
    command = [
        executable,
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        script,
    ]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            timeout=timeout,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    try:
        return completed.stdout.decode("utf-8", errors="ignore").strip()
    except (LookupError, AttributeError):
        return None


def _collect_windows_metrics(top_n: int) -> dict[str, Any]:
    """通过只读 PowerShell 采集 CPU、内存与 Top 进程；失败时返回空字典。"""
    script = (
        "$ErrorActionPreference='Stop';[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "$os=Get-CimInstance Win32_OperatingSystem;"
        "$cpu=(Get-CimInstance Win32_Processor | "
        "Measure-Object -Property LoadPercentage -Average).Average;"
        "$procs=Get-Process | Sort-Object -Property WorkingSet64 -Descending | "
        f"Select-Object -First {top_n} "
        "Name,Id,@{n='ws_mb';e={[math]::Round($_.WorkingSet64/1MB,1)}},"
        "@{n='cpu_s';e={[math]::Round($_.CPU,1)}};"
        "@{cpu_load=[math]::Round($cpu,1);"
        "total_mem_mb=[math]::Round($os.TotalVisibleMemorySize/1KB,1);"
        "free_mem_mb=[math]::Round($os.FreePhysicalMemory/1KB,1);"
        "top_processes=@($procs)} | ConvertTo-Json -Depth 4 -Compress"
    )
    raw = _run_powershell(script, timeout=5.0)
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if not isinstance(payload, dict):
        return {}
    result: dict[str, Any] = {}
    cpu_load = payload.get("cpu_load")
    if isinstance(cpu_load, (int, float)):
        result["cpu_load_percent"] = round(float(cpu_load), 1)
    total_mem = payload.get("total_mem_mb")
    free_mem = payload.get("free_mem_mb")
    if isinstance(total_mem, (int, float)) and total_mem > 0:
        total = float(total_mem)
        free = float(free_mem) if isinstance(free_mem, (int, float)) else 0.0
        used = max(total - free, 0.0)
        result["memory"] = {
            "total_mb": round(total, 1),
            "free_mb": round(free, 1),
            "used_mb": round(used, 1),
            "used_percent": round(used / total * 100, 1),
        }
    processes = payload.get("top_processes")
    if isinstance(processes, list):
        cleaned: list[dict[str, Any]] = []
        for item in processes:
            if not isinstance(item, dict):
                continue
            cleaned.append(
                {
                    "name": item.get("Name"),
                    "pid": item.get("Id"),
                    "working_set_mb": item.get("ws_mb"),
                    "cpu_seconds": item.get("cpu_s"),
                }
            )
        if cleaned:
            result["top_processes"] = cleaned
    return result


def _read_linux_cpu_times(proc_root: Path) -> tuple[int, int] | None:
    """读取 Linux `/proc/stat` 首行 CPU 时间片，返回 `(total, idle_plus_iowait)`。"""
    stat_path = proc_root / "stat"
    try:
        with stat_path.open("r", encoding="utf-8", errors="ignore") as handle:
            first_line = handle.readline().strip()
    except OSError:
        return None
    if not first_line.startswith("cpu "):
        return None
    parts = first_line.split()[1:]
    if len(parts) < 4:
        return None
    try:
        values = [int(item) for item in parts]
    except ValueError:
        return None
    # guest / guest_nice 已计入 user / nice。
    total = sum(values[:8])
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    return total, idle


def _parse_linux_meminfo(proc_root: Path) -> dict[str, float] | None:
    """解析 Linux `/proc/meminfo`，输出与 Windows 同构的 MB 级内存字典。"""
    meminfo_path = proc_root / "meminfo"
    try:
        content = meminfo_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    fields: dict[str, int] = {}
    for line in content.splitlines():
        if ":" not in line:
            continue
        key, raw_val = line.split(":", 1)
        tokens = raw_val.strip().split()
        if not tokens:
            continue
        try:
            fields[key.strip()] = int(tokens[0])
        except ValueError:
            continue
    total_kb = fields.get("MemTotal")
    if not total_kb or total_kb <= 0:
        return None
    avail_kb = fields.get("MemAvailable")
    if avail_kb is None:
        avail_kb = (
            fields.get("MemFree", 0)
            + fields.get("Buffers", 0)
            + fields.get("Cached", 0)
        )
    avail_kb = max(0, min(avail_kb, total_kb))
    total_mb = total_kb / 1024.0
    free_mb = avail_kb / 1024.0
    used_mb = max(total_mb - free_mb, 0.0)
    return {
        "total_mb": round(total_mb, 1),
        "free_mb": round(free_mb, 1),
        "used_mb": round(used_mb, 1),
        "used_percent": round(used_mb / total_mb * 100.0, 1),
    }


def _collect_linux_processes(
    proc_root: Path,
    top_n: int,
    clk_tck: float,
) -> list[dict[str, Any]]:
    """遍历 `/proc/<pid>` 采集 Top N 进程（按内存降序），不依赖外部 `ps` 命令。"""
    procs: list[dict[str, Any]] = []
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return procs

    for entry in entries:
        check_cancelled()
        if not entry.name.isdigit() or not entry.is_dir():
            continue
        pid = int(entry.name)
        name = ""
        rss_kb = 0
        cpu_seconds = 0.0

        try:
            name = (entry / "comm").read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            pass

        try:
            status_text = (entry / "status").read_text(encoding="utf-8", errors="ignore")
            for line in status_text.splitlines():
                if not name and line.startswith("Name:"):
                    name = line.split(":", 1)[1].strip()
                elif line.startswith("VmRSS:"):
                    tokens = line.split(":", 1)[1].strip().split()
                    if tokens:
                        rss_kb = int(tokens[0])
        except (OSError, ValueError):
            pass

        try:
            stat_text = (entry / "stat").read_text(encoding="utf-8", errors="ignore").strip()
            rparen = stat_text.rfind(")")
            if rparen != -1:
                # 最后一个 ')' 之后的字段依次为 state(0), ppid(1), ..., utime(11), stime(12)
                after = stat_text[rparen + 1 :].split()
                if len(after) > 12:
                    utime = int(after[11])
                    stime = int(after[12])
                    cpu_seconds = (utime + stime) / clk_tck
        except (OSError, ValueError):
            pass

        if not name and rss_kb == 0:
            continue
        procs.append(
            {
                "name": name or str(pid),
                "pid": pid,
                "working_set_mb": round(rss_kb / 1024.0, 1),
                "cpu_seconds": round(cpu_seconds, 1),
            }
        )

    procs.sort(key=lambda item: (item["working_set_mb"], item["cpu_seconds"]), reverse=True)
    return procs[:top_n]


def _collect_linux_metrics(
    top_n: int,
    proc_root: Path = Path("/proc"),
    sample_interval: float = 0.15,
) -> dict[str, Any]:
    """通过只读 Linux `/proc` 采集 CPU、内存与 Top 进程，兼容极简容器镜像。"""
    result: dict[str, Any] = {}

    if sample_interval > 0:
        first = _read_linux_cpu_times(proc_root)
        if first is not None:
            time.sleep(sample_interval)
            second = _read_linux_cpu_times(proc_root)
            if second is not None:
                total_delta = second[0] - first[0]
                idle_delta = second[1] - first[1]
                if total_delta > 0:
                    busy_ratio = max(0.0, min(1.0, 1.0 - (idle_delta / total_delta)))
                    result["cpu_load_percent"] = round(busy_ratio * 100.0, 1)

    memory = _parse_linux_meminfo(proc_root)
    if memory is not None:
        result["memory"] = memory

    clk_tck = 100.0
    sysconf = getattr(os, "sysconf", None)
    if callable(sysconf):
        try:
            clk_tck = float(sysconf("SC_CLK_TCK")) or 100.0
        except (ValueError, OSError):
            clk_tck = 100.0

    top_processes = _collect_linux_processes(proc_root, top_n, clk_tck)
    if top_processes:
        result["top_processes"] = top_processes

    return result


def inspect_system_health(top_n: int = 5) -> dict[str, Any]:
    """采集平台、Python 版本、磁盘占用与 CPU/内存/Top 进程等只读健康信息。"""
    try:
        safe_top_n = int(top_n)
    except (TypeError, ValueError):
        safe_top_n = 5
    safe_top_n = max(1, min(safe_top_n, 20))

    result: dict[str, Any] = {
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "version": platform.version(),
            "machine": platform.machine(),
            "node": platform.node(),
            "platform": sys.platform,
        },
        "python": {
            "version": platform.python_version(),
            "implementation": platform.python_implementation(),
            "executable": sys.executable,
        },
        "collected_at": datetime.now().isoformat(timespec="seconds"),
    }

    try:
        usage = shutil.disk_usage(Path.cwd().anchor or os.sep)
        result["disk"] = {
            "path": Path.cwd().anchor or os.sep,
            "total_gb": round(usage.total / 1024**3, 2),
            "used_gb": round(usage.used / 1024**3, 2),
            "free_gb": round(usage.free / 1024**3, 2),
            "used_percent": round(usage.used / usage.total * 100, 1)
            if usage.total
            else None,
        }
    except OSError as exc:
        result["disk"] = {"error": f"磁盘信息获取失败: {exc}"}

    if sys.platform == "win32":
        metrics = _collect_windows_metrics(safe_top_n)
        if metrics:
            result.update(metrics)
            result["note"] = "CPU/内存/进程数据来自只读 PowerShell CIM 查询"
        else:
            result["note"] = (
                "PowerShell 不可用或查询超时，仅返回平台与磁盘信息；"
                "CPU/内存/进程数据缺失不影响其他检查"
            )
    elif sys.platform.startswith("linux"):
        metrics = _collect_linux_metrics(safe_top_n)
        if metrics:
            result.update(metrics)
            result["note"] = "CPU/内存/进程数据来自只读 Linux /proc 采集"
        else:
            result["note"] = "Linux /proc 不可读，仅返回平台与磁盘信息"
    else:
        result["note"] = "非 Windows / Linux 平台，仅返回平台与磁盘信息"

    load_avg = getattr(os, "getloadavg", None)
    if callable(load_avg):
        try:
            result["load_average"] = [round(value, 2) for value in load_avg()]
        except OSError:
            pass

    return result


def make_search_local_files(allowed_roots: list[Path]):
    """构造绑定 allowed_roots 的 search_local_files 工具函数。"""

    def search_local_files(
        query: str, root: str = "", max_results: int = 20
    ) -> dict[str, Any]:
        """在允许目录内按文件名与文本内容检索关键字。"""
        keyword = str(query or "").strip()
        if not keyword:
            raise ValueError("query 不能为空")
        try:
            limit = int(max_results)
        except (TypeError, ValueError):
            limit = 20
        limit = max(1, min(limit, 200))

        if root and str(root).strip():
            base = resolve_allowed_path(root, allowed_roots)
            if not base.is_dir():
                raise NotADirectoryError(f"检索根目录不存在或不是目录: {root}")
            bases = [base]
        else:
            bases = []
            for candidate in allowed_roots or []:
                try:
                    resolved = resolve_allowed_path(candidate, allowed_roots)
                except OSError:
                    continue
                if resolved.is_dir() and resolved not in bases:
                    bases.append(resolved)
            if not bases:
                raise PermissionError("没有可检索的允许根目录")

        needle = keyword.lower()
        if len(needle) > 256:
            raise ValueError("关键字不能超过 256 个字符")
        matches: list[dict[str, Any]] = []
        visited = scanned = skipped = 0

        def summary(truncated: bool) -> dict[str, Any]:
            return {"query": keyword, "count": len(matches), "matches": matches,
                    "truncated": truncated, "skipped": skipped, "scanned_bytes": scanned}

        for base in bases:
            pending = [base]
            while pending:
                current = pending.pop()
                check_cancelled()
                if is_link(current):
                    continue
                with os.scandir(current) as entries:
                    for entry in entries:
                        check_cancelled()
                        visited += 1
                        if visited > MAX_SCAN_FILES:
                            return summary(True)
                        path = Path(entry.path)
                        try:
                            if is_link(path) or _is_hidden(path):
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                if entry.name not in SKIP_DIRS:
                                    pending.append(path)
                                continue
                            if path.suffix.lower() not in LOG_TYPES or not entry.is_file(follow_symlinks=False):
                                continue
                            size = entry.stat(follow_symlinks=False).st_size
                            if size > MAX_CONTENT_BYTES:
                                skipped += 1
                                continue
                            if scanned + size > MAX_SCAN_BYTES:
                                return summary(True)
                            with open_allowed_text(path, allowed_roots) as handle:
                                scanned += size
                                # 文件在扫描中仍可能增长，避免读取无穷追加流。
                                content = handle.read(MAX_CONTENT_BYTES + 1)
                                if "\x00" in content:
                                    skipped += 1
                                    continue
                                name = display_path(path, allowed_roots)
                                if needle in entry.name.lower():
                                    matches.append({"file": name, "line": None, "snippet": "文件名匹配"})
                                    if len(matches) >= limit:
                                        return summary(True)
                                for line_no, line in enumerate(content.splitlines(), 1):
                                    if line_no % 128 == 0:
                                        check_cancelled()
                                    if needle in line.lower():
                                        matches.append({"file": name, "line": line_no, "snippet": _truncate(line)})
                                        if len(matches) >= limit:
                                            return summary(True)
                        except OSError:
                            skipped += 1
        return summary(False)

    return search_local_files


# 正则可能长期占用解释器。用户输入只作为 JSON 数据写入隔离子进程的标准输入。
_FILTER_PROGRAM = """
import json, re, sys
pattern, lines = json.loads(sys.stdin.buffer.read())
try:
    regex = re.compile(pattern, re.IGNORECASE)
except (re.error, OverflowError):
    sys.exit(2)
sys.stdout.buffer.write(json.dumps([n for n, line in enumerate(lines) if regex.search(line)]).encode())
"""


def _filter_lines(pattern: str, lines: list[str]) -> list[str]:
    if not pattern:
        return lines
    if len(pattern) > 128:
        raise ValueError("正则过滤表达式过长")
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-c", _FILTER_PROGRAM],
            input=json.dumps([pattern, lines], ensure_ascii=False).encode("utf-8"),
            capture_output=True, timeout=1.5, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("正则过滤超时") from exc
    if result.returncode != 0:
        raise ValueError("无效的正则表达式")
    return [lines[i] for i in json.loads(result.stdout)]


def make_read_log_tail(allowed_roots: list[Path]):
    """尾部只读取有限字节；无法精确获知全文件行数时返回 null。"""

    def read_log_tail(file_path: str, lines: int = 50, pattern: str = "") -> dict[str, Any]:
        resolved = resolve_allowed_path(file_path, allowed_roots)
        wanted = max(1, min(int(lines), 500))
        check_cancelled()
        with open_allowed_binary(resolved, allowed_roots) as handle:
            size = handle.seek(0, os.SEEK_END)
            start = max(0, size - MAX_TAIL_BYTES)
            if start > 0:
                # 往前多读 1 字节，准确判断窗口是否刚好对齐行边界。
                handle.seek(start - 1)
                chunk = handle.read(MAX_TAIL_BYTES + 1)
                prev_byte, data = chunk[:1], chunk[1:]
            else:
                handle.seek(0)
                prev_byte, data = b"", handle.read(MAX_TAIL_BYTES)
            if b"\x00" in data:
                raise PermissionError("拒绝读取二进制文件")
        check_cancelled()
        if start > 0 and prev_byte == b"\r" and data.startswith(b"\n"):
            data = data[1:]
        raw = data.decode("utf-8-sig", "replace").splitlines()
        if start > 0 and prev_byte not in (b"\n", b"\r") and len(raw) > 1:
            raw = raw[1:]
        tail = raw[-wanted:]
        truncated = bool(start or len(raw) > wanted or any(len(s) > MAX_TAIL_LINE for s in tail))
        content = _filter_lines(str(pattern or "").strip(), [s[:MAX_TAIL_LINE] for s in tail])
        return {
            "file": display_path(resolved, allowed_roots),
            "total_lines": None if start else len(raw),
            "returned_lines": len(content),
            "content": content,
            "truncated": truncated,
        }

    return read_log_tail


def build_local_ops_tool_specs(allowed_roots: list[Path]) -> list[ToolSpec]:
    """构造本地运维类工具规格列表（绑定 allowed_roots）。"""
    search_handler = make_search_local_files(allowed_roots)
    tail_handler = make_read_log_tail(allowed_roots)
    return [
        ToolSpec(
            name="inspect_system_health",
            description=(
                "只读采集系统健康信息：操作系统与 Python 版本、磁盘占用、"
                "以及 Windows 或 Linux 下的 CPU 负载、内存占用与 Top N 进程。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "top_n": {
                        "type": "integer",
                        "description": "返回的进程数量，默认 5，范围 1-20。",
                    }
                },
                "required": [],
                "additionalProperties": False,
            },
            handler=kwargs_handler(inspect_system_health),
            timeout_seconds=15.0,
        ),
        ToolSpec(
            name="search_local_files",
            description=(
                "在允许访问的目录内按关键字检索文件名与文本内容（大小写不敏感，"
                "跳过二进制、隐藏文件与 .git 等目录）。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索关键字，不能为空。"},
                    "root": {
                        "type": "string",
                        "description": "检索根目录，必须位于允许目录内；留空则检索全部允许目录。",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "最多返回的匹配条数，默认 20。",
                    },
                },
                "required": ["query"],
                "additionalProperties": False,
            },
            handler=kwargs_handler(search_handler),
            timeout_seconds=20.0,
        ),
        ToolSpec(
            name="read_log_tail",
            description=(
                "读取日志文件末尾若干行（1-500），可用正则表达式过滤关键行。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "日志文件路径，必须位于允许目录内。",
                    },
                    "lines": {
                        "type": "integer",
                        "description": "读取的末尾行数，默认 50，范围 1-500。",
                    },
                    "pattern": {
                        "type": "string",
                        "description": "可选的正则过滤表达式，大小写不敏感。",
                    },
                },
                "required": ["file_path"],
                "additionalProperties": False,
            },
            handler=kwargs_handler(tail_handler),
            timeout_seconds=15.0,
        ),
    ]
