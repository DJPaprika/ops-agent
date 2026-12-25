# Step 01: Core Agent (`llm_client`, `storage`, `engine`)

## Workspace & Ownership
- **Workspace**: `D:\workspace\ops-agent`
- **Owned Files (ONLY create/edit these)**:
  - `agent/__init__.py`
  - `agent/llm_client.py`
  - `agent/storage.py`
  - `agent/engine.py`
- **Out-of-Scope (DO NOT touch)**: `agent/tools/*`, `web/*`, `app.py`, `config.toml`, `start_llm.ps1`, `README.md`, `sample_data/*`, `tests/*`, `docs/*`.
- **Constraint**: Pure Python 3.14 standard library only (zero third-party pip packages). Comments/docstrings in Simplified Chinese; identifiers in English.

## Detailed Specifications

### 1. `agent/__init__.py`
Export `LLMConfig`, `LLMClient`, `LLMResponse`, `ToolCall`, `SessionStore`, `AgentEngine`.

### 2. `agent/llm_client.py`
- `@dataclass class LLMConfig`:
  - `base_url: str = "http://127.0.0.1:8080/v1"`
  - `api_key: str = "local"`
  - `model: str = "Qwen3.5-9B"`
  - `temperature: float = 0.2`
  - `timeout_seconds: float = 120.0`
- `@dataclass class ToolCall`:
  - `id: str`
  - `name: str`
  - `arguments: dict[str, Any]`
- `@dataclass class LLMResponse`:
  - `content: str`
  - `reasoning: str`
  - `tool_calls: list[ToolCall]`
  - `raw: dict[str, Any]`
- `def split_think_tags(text: str) -> tuple[str, str]`:
  - Extract all `<think>...</think>` blocks (multiline/dotall) as `reasoning` (joined with `\n`), and return `(remaining_content.strip(), reasoning.strip())`.
- `def parse_fallback_tool_calls(text: str) -> tuple[list[ToolCall], str]`:
  - Parse `<tool_call>{...}</tool_call>` blocks where JSON contains `"name"` and `"arguments"` (dict or JSON string). Assign generated IDs like `call_fallback_1`, `call_fallback_2` if absent. Return `(tool_calls, cleaned_text.strip())`.
- `class LLMClient`:
  - `__init__(self, config: LLMConfig)`
  - `health_check(self) -> dict[str, Any]`: `GET {base_url.rstrip('/')}/models` via `urllib.request`, returning `{"ok": True, "models": [...], "base_url": ...}` or `{"ok": False, "error": "..."}`.
  - `chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None) -> LLMResponse`:
    - `POST {base_url.rstrip('/')}/chat/completions` with `Authorization: Bearer {api_key}`, JSON payload `{model, messages, temperature, stream: False}` plus `tools` & `tool_choice: "auto"` when `tools` is provided and non-empty.
    - Parse `choices[0].message`:
      - Extract `reasoning_content` if present; also run `split_think_tags` on `content` and merge reasoning.
      - Extract native `tool_calls` (parsing JSON `function.arguments` safely, fallback to `{}` or `{"_raw": ...}` if malformed JSON).
      - If no native `tool_calls`, run `parse_fallback_tool_calls` on content.
    - Raise `RuntimeError` with clear message on HTTP/network/JSON errors.

### 3. `agent/storage.py`
- `class SessionStore`:
  - `__init__(self, db_path: str | Path)` (create parent dirs if needed, use `sqlite3.connect(..., check_same_thread=False)` + `threading.Lock()`).
  - Initialize tables on startup:
    - `sessions (id TEXT PRIMARY KEY, title TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)`
    - `messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, reasoning TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)`
    - `tool_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, step INTEGER NOT NULL, tool_name TEXT NOT NULL, arguments_json TEXT NOT NULL, result_json TEXT NOT NULL, duration_ms INTEGER NOT NULL, created_at TEXT NOT NULL)`
  - Methods:
    - `create_session(self, title: str = "新会话") -> dict[str, Any]` (UUID hex id, ISO timestamp)
    - `list_sessions(self) -> list[dict[str, Any]]` (ordered by `updated_at DESC`)
    - `get_session(self, session_id: str) -> dict[str, Any] | None` (returns `{id, title, created_at, updated_at, messages: [...], tool_runs: [...]}` or `None`)
    - `delete_session(self, session_id: str) -> bool`
    - `add_message(self, session_id: str, role: str, content: str, reasoning: str = "") -> dict[str, Any]` (also bumps `sessions.updated_at`; if `role == "user"` and session title is `"新会话"`, auto-updates title to first 24 chars of content)
    - `add_tool_run(self, session_id: str, step: int, tool_name: str, arguments: dict[str, Any], result: dict[str, Any], duration_ms: int) -> dict[str, Any]`

### 4. `agent/engine.py`
- `DEFAULT_SYSTEM_PROMPT`: Chinese system prompt defining OpsAgent as a local operations & security log analysis assistant that prioritizes verifiable facts from registered read-only tools and never fabricates metrics or log entries.
- `class AgentEngine`:
  - `__init__(self, llm: LLMClient, registry: Any, store: SessionStore, max_steps: int = 6, max_obs_chars: int = 4000, system_prompt: str = DEFAULT_SYSTEM_PROMPT)`
  - Note: `registry` exposes `.openai_schemas() -> list[dict]` and `.execute(name: str, arguments: dict | str) -> dict`.
  - `run_turn(self, session_id: str, user_message: str, on_event: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]`:
    - Ensure session exists (raise `ValueError` if not).
    - Persist user message via `store.add_message(session_id, "user", user_message)`.
    - Build `messages` from `[{"role": "system", "content": self.system_prompt}]` + stored session history (`user`/`assistant` messages).
    - Helper `emit(event_type: str, **payload)` calls `on_event({"type": event_type, **payload})` safely.
    - Loop `step` from `1` to `self.max_steps`:
      - Call `self.llm.chat(messages, tools=self.registry.openai_schemas())`.
      - If `resp.reasoning`: `emit("thought", step=step, content=resp.reasoning)`.
      - If `resp.tool_calls`:
        - Append assistant message with `tool_calls` (OpenAI format) to local `messages` list for multi-turn tool loop.
        - For each `tc` in `resp.tool_calls`:
          - `emit("tool_call", step=step, id=tc.id, name=tc.name, arguments=tc.arguments)`
          - Measure duration (`time.perf_counter()`), call `res = self.registry.execute(tc.name, tc.arguments)`.
          - Serialize `res` to JSON (`ensure_ascii=False`), truncate to `self.max_obs_chars` with `"... [truncated]"` suffix if longer.
          - Persist via `self.store.add_tool_run(session_id, step, tc.name, tc.arguments, res, duration_ms)`.
          - `emit("tool_result", step=step, id=tc.id, name=tc.name, result=res, duration_ms=duration_ms)`
          - Append `{"role": "tool", "tool_call_id": tc.id, "name": tc.name, "content": obs_text}` to `messages`.
        - Continue to next step.
      - Else (no tool calls):
        - Final answer is `resp.content` (or fallback summary if empty).
        - Persist via `self.store.add_message(session_id, "assistant", answer, reasoning="\n".join(all_thoughts))`.
        - `emit("answer", step=step, content=answer)`
        - `emit("done", session_id=session_id, steps=step)`
        - Return `{"session_id": session_id, "answer": answer, "reasoning": ..., "steps": step}`.
    - If loop finishes all `max_steps` without final answer:
      - Build graceful closing message `"已达到最大工具调用步数限制，以上为当前收集到的分析结果。"`
      - Persist assistant message, emit `answer` and `done`, and return result dict.

## Verification
After completing your owned files, run:
`python -m py_compile agent/__init__.py agent/llm_client.py agent/storage.py agent/engine.py`
