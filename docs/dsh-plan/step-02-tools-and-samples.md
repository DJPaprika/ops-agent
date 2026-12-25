# Step 02: Tools Registry, Security/Ops Tools, and Sample Data

## Workspace & Ownership
- **Workspace**: `D:\workspace\ops-agent`
- **Owned Files (ONLY create/edit these)**:
  - `agent/tools/__init__.py`
  - `agent/tools/security_logs.py`
  - `agent/tools/local_ops.py`
  - `sample_data/endpoint_alerts.jsonl`
  - `sample_data/av_daily.csv`
- **Out-of-Scope (DO NOT touch)**: `agent/__init__.py`, `agent/llm_client.py`, `agent/storage.py`, `agent/engine.py`, `web/*`, `app.py`, `config.toml`, `start_llm.ps1`, `README.md`, `tests/*`, `docs/*`.
- **Constraint**: Pure Python 3.14 standard library only (zero third-party pip packages). All tools must be strictly **read-only** on the filesystem/OS and validate paths safely. Comments/docstrings in Simplified Chinese; identifiers in English.

## Detailed Specifications

### 1. `agent/tools/__init__.py`
- `@dataclass class ToolSpec`:
  - `name: str`
  - `description: str`
  - `parameters: dict[str, Any]`
  - `handler: Callable[[dict[str, Any]], Any]`
  - `timeout_seconds: float = 15.0`
- `class ToolRegistry`:
  - `register(self, spec: ToolSpec) -> None`
  - `list_specs(self) -> list[dict[str, Any]]` -> list of `{"name": ..., "description": ..., "parameters": ...}`
  - `openai_schemas(self) -> list[dict[str, Any]]` -> list of `{"type": "function", "function": {"name": ..., "description": ..., "parameters": ...}}`
  - `execute(self, name: str, arguments: dict[str, Any] | str) -> dict[str, Any]`:
    - Check if `name` is registered; if not return `{"ok": False, "error": f"未知工具: {name}"}`.
    - If `arguments` is `str`, `json.loads` it (empty string -> `{}`); if invalid JSON or non-dict, return `{"ok": False, "error": "..."}`.
    - Run `spec.handler(args)` inside `concurrent.futures.ThreadPoolExecutor(max_workers=1)` with `future.result(timeout=spec.timeout_seconds)`.
    - On success return `{"ok": True, "result": result}`; on timeout or any exception return `{"ok": False, "error": str(exc)}`.
- Helper `resolve_allowed_path(file_path: str | Path, allowed_roots: list[Path]) -> Path`:
  - Resolve `file_path` (if relative, try resolving against each allowed root or current working dir, checking if the resolved path `is_relative_to(root.resolve())` for any root in `allowed_roots`).
  - Raise `PermissionError` if path escapes all `allowed_roots`.
- `def build_default_registry(allowed_roots: list[str | Path]) -> ToolRegistry`:
  - Register all 5 tools from `security_logs.py` and `local_ops.py`:
    1. `parse_security_alerts`
    2. `generate_incident_report`
    3. `inspect_system_health`
    4. `search_local_files`
    5. `read_log_tail`

### 2. `agent/tools/security_logs.py`
Implement factory/registration or tool functions bound to `allowed_roots`:
- `parse_security_alerts(file_path: str) -> dict`:
  - Validate `file_path` against `allowed_roots` via `resolve_allowed_path`.
  - Support `.jsonl` (each line JSON with fields like `timestamp`, `host`, `ip`, `alert_type`, `severity`, `status`, `detail`) and `.csv` (UTF-8 / UTF-8-SIG via `csv.DictReader`, supporting daily AV/endpoint columns such as `date`, `host`, `ip`, `virus_name`, `action_result`, `source_path`, `status` or `alert_type`).
  - Return structured stats:
    - `file`: resolved relative/display name
    - `total_alerts`: int
    - `by_type`: dict[str, int]
    - `by_severity`: dict[str, int]
    - `by_status`: dict[str, int]
    - `top_hosts`: list of `{"host": ..., "count": ...}` (top 5)
    - `outbound_violations`: list of alerts matching 违规外联 / outbound violation
    - `open_alerts`: list of unclosed alerts (status not in `{"已闭环", "已修复", "closed", "resolved"}`)
- `generate_incident_report(title: str, summary_data: dict, shift: str = "白班") -> dict`:
  - Format `title`, `shift`, and `summary_data` (either dict or JSON string if model passes stringified JSON) into clean Markdown incident/shift report (`markdown` string + `generated_at` timestamp). Pure string formatting, no disk writes.

### 3. `agent/tools/local_ops.py`
Implement strictly read-only system & file inspection tools bound to `allowed_roots`:
- `inspect_system_health(top_n: int = 5) -> dict`:
  - Read-only collection of OS platform, Python version, disk usage (`shutil.disk_usage`), and CPU/memory/top processes:
    - On Windows (`sys.platform == "win32"`), attempt lightweight PowerShell / `cim` read-only query with short timeout (e.g., 5s) for CPU load, total/free physical memory, and top `top_n` processes by WorkingSet/CPU.
    - Gracefully degrade without failing if PowerShell is unavailable or times out (return disk + platform + note).
- `search_local_files(query: str, root: str = "", max_results: int = 20) -> dict`:
  - Validate `root` (if non-empty) is inside `allowed_roots`; if empty, search across all `allowed_roots`.
  - Walk files (limit file size e.g. <= 1 MB for content search, skip binary/hidden `.git`), match case-insensitive `query` against filename and text lines (`utf-8` with `errors="ignore"`).
  - Return `{"query": query, "count": len(matches), "matches": [{"file": ..., "line": int | None, "snippet": ...}, ...]}`.
- `read_log_tail(file_path: str, lines: int = 50, pattern: str = "") -> dict`:
  - Validate `file_path` inside `allowed_roots`. Clamp `lines` to `1..500`.
  - Read last `lines` lines; if `pattern` is non-empty, filter with `re.search(pattern, line, re.IGNORECASE)` (catch invalid regex cleanly).
  - Return `{"file": ..., "total_lines": ..., "returned_lines": ..., "content": [...]}`.

### 4. Sample Data
- `sample_data/endpoint_alerts.jsonl`: 12 realistic sanitized endpoint security alerts (违规外联、病毒木马查杀、双网卡告警、绕过准入认证), with mix of severity (`高`, `中`, `低`) and status (`未闭环`, `处理中`, `已闭环`) across hosts like `KM-IV-PC012`, `KM-V-SRV004`, etc.
- `sample_data/av_daily.csv`: 10 rows of UTF-8 CSV endpoint AV scan records (`timestamp,host,ip,alert_type,severity,virus_name,source_path,status`).

## Verification
After completing your owned files, run:
`python -m py_compile agent/tools/__init__.py agent/tools/security_logs.py agent/tools/local_ops.py`
