# Step 03: Web Server (SSE), Frontend UI, Config, Startup & Tests

## Workspace & Ownership
- **Workspace**: `D:\workspace\ops-agent`
- **Owned Files (ONLY create/edit these)**:
  - `web/__init__.py`
  - `web/server.py`
  - `web/static/index.html`
  - `web/static/style.css`
  - `web/static/app.js`
  - `app.py`
  - `config.toml`
  - `start_llm.ps1`
  - `README.md`
  - `tests/test_tools.py`
  - `tests/test_engine.py`
  - `tests/test_server.py`
- **Out-of-Scope (DO NOT touch)**: `agent/__init__.py`, `agent/llm_client.py`, `agent/storage.py`, `agent/engine.py`, `agent/tools/*`, `sample_data/*`, `docs/*`.
- **Constraint**: Pure Python 3.14 standard library only (`tomllib`, `http.server`, `json`, `urllib`, `unittest`, etc. — NO Flask/FastAPI/pytest). Comments/docstrings in Simplified Chinese; identifiers in English.

## Imported Contracts (from Step 01 & Step 02)
- `agent.LLMConfig(base_url, api_key, model, temperature, timeout_seconds)`
- `agent.LLMClient(config)` -> `.health_check() -> dict`, `.chat(messages, tools=None) -> LLMResponse`
- `agent.LLMResponse(content, reasoning, tool_calls, raw)` & `agent.ToolCall(id, name, arguments)`
- `agent.SessionStore(db_path)` -> `.create_session(title)`, `.list_sessions()`, `.get_session(session_id)`, `.delete_session(session_id)`, `.add_message(...)`, `.add_tool_run(...)`
- `agent.AgentEngine(llm, registry, store, max_steps=6, max_obs_chars=4000)` -> `.run_turn(session_id, user_message, on_event=None) -> dict`
- `agent.tools.build_default_registry(allowed_roots)` -> `.list_specs()`, `.openai_schemas()`, `.execute(name, arguments)`

## Detailed Specifications

### 1. `config.toml`
```toml
[llm]
base_url = "http://127.0.0.1:8080/v1"
api_key = "local"
model = "Qwen3.5-9B"
temperature = 0.2
timeout_seconds = 120.0

[agent]
max_steps = 6
max_obs_chars = 4000
allowed_roots = ["sample_data", "logs"]

[server]
host = "127.0.0.1"
port = 8090
db_path = "logs/ops_agent.db"
```

### 2. `start_llm.ps1`
PowerShell script to launch local `llama-server.exe`:
- Default model path: `D:\workspace\tools\llm\models\Qwen3.5-9B-Q4_K_M.gguf`
- Default server exe: `D:\toolchains\llama.cpp\llama-server.exe`
- Check both exist before launching; launch with `--ngl 99 --ctx-size 16384 --jinja --port 8080`.

### 3. `web/__init__.py` & `web/server.py`
- `create_server(host: str, port: int, engine: AgentEngine, store: SessionStore, registry: ToolRegistry, llm: LLMClient) -> ThreadingHTTPServer`
- HTTP routes:
  - `GET /` -> serve `web/static/index.html` (`text/html; charset=utf-8`)
  - `GET /static/<file>` -> safely serve `.css` / `.js` from `web/static` (prevent `..` traversal)
  - `GET /api/health` -> JSON `{"ok": True, "server": "ops-agent", "llm": llm.health_check()}`
  - `GET /api/tools` -> JSON `{"tools": registry.list_specs()}`
  - `GET /api/sessions` -> JSON `{"sessions": store.list_sessions()}`
  - `POST /api/sessions` -> create session (`{"title": ...}` optional), return 201 JSON
  - `GET /api/sessions/<id>` -> return session with `messages` and `tool_runs`, or 404
  - `DELETE /api/sessions/<id>` -> delete session, return 200 or 404
  - `POST /api/chat`:
    - Parse JSON `{"session_id": "...", "message": "..."}` (if `session_id` missing, auto-create session).
    - Respond with HTTP 200, `Content-Type: text/event-stream; charset=utf-8`, `Cache-Control: no-cache`, `X-Accel-Buffering: no`.
    - Call `engine.run_turn(session_id, message, on_event=...)`, writing `data: <json>\n\n` and calling `self.wfile.flush()` on each event (including `session` event first so frontend knows `session_id`). If exception occurs, emit `{"type": "error", "message": str(exc)}`.

### 4. `web/static/index.html`, `style.css`, `app.js`
- Dark-themed Operations & Security Log Console (inspired by modern dark dev tools, responsive layout).
- Left sidebar:
  - LLM status badge (`/api/health`) + registered tools count (`/api/tools`, clickable modal/drawer to inspect tool schemas)
  - "+ 新建会话" button + session history list with delete button
  - Quick demo prompts:
    1. "分析护网终端告警并出值班日报" (`请分析 sample_data/endpoint_alerts.jsonl 中的终端安全告警，重点排查违规外联和未闭环项，并生成一份白班值班日报。`)
    2. "核查病毒查杀日报 CSV" (`请统计 sample_data/av_daily.csv 的病毒木马查杀情况，列出未修复项和 TOP 主机。`)
    3. "巡检本机状态与目录文件" (`请检查当前系统运行状态，并在允许目录中搜索所有示例数据文件。`)
- Right main chat area:
  - Message stream rendering User messages, Assistant Markdown/formatted answers, collapsible `Thought` blocks, and structured `Tool Call` -> `Observation` cards (showing arguments JSON, duration_ms, ok/error badge, result preview).
  - SSE stream reader using `fetch` + `ReadableStream` (`TextDecoder` line buffering on `\n\n`).

### 5. `app.py` & `README.md`
- `app.py`: Load `config.toml` via `tomllib`, resolve `allowed_roots` and `db_path` relative to project root, build `LLMClient`, `SessionStore`, `ToolRegistry`, `AgentEngine`, start `create_server` (support `--port` and `--config` CLI flags), handle `KeyboardInterrupt`.
- `README.md`: Concise Chinese documentation covering architecture (ReAct loop + Tool Registry + SSE UI), quick start (`start_llm.ps1` + `python app.py`), tool list, safety boundaries (read-only + path allowlist), and test command.

### 6. Unit Tests (`tests/test_tools.py`, `tests/test_engine.py`, `tests/test_server.py`)
Use Python standard library `unittest` (and `unittest.mock` / `tempfile`), **zero real LLM or network dependencies**:
- `tests/test_tools.py`:
  - Test `parse_security_alerts` on `sample_data/endpoint_alerts.jsonl` and `sample_data/av_daily.csv`.
  - Test `generate_incident_report` produces Markdown with title & shift.
  - Test `search_local_files` & `read_log_tail` work inside allowed roots and **reject `../` path traversal** (`ok=False`).
  - Test `ToolRegistry.execute` timeout handling and unknown tool error.
- `tests/test_engine.py`:
  - Mock `LLMClient.chat` for multi-step ReAct sequence (Step 1 returns `ToolCall` + reasoning -> Step 2 returns final answer), verify events (`thought`, `tool_call`, `tool_result`, `answer`, `done`) and SQLite persistence in `SessionStore`.
  - Test `<think>...</think>` and `<tool_call>...</tool_call>` fallback parsing in `llm_client.py`.
  - Test `max_steps` cap stops infinite tool loops gracefully.
- `tests/test_server.py`:
  - Spin up `create_server("127.0.0.1", 0, ...)` on ephemeral port with mocked LLM in background thread.
  - Test `GET /`, `GET /api/tools`, `POST /api/sessions`, `GET /api/sessions`, `POST /api/chat` (verify SSE `data:` frames arrive and contain `tool_call` / `answer` / `done`), and `DELETE /api/sessions/<id>`.

## Verification
After completing your owned files, run:
`python -m py_compile app.py web/__init__.py web/server.py`
`python -m unittest discover -s tests -v`
