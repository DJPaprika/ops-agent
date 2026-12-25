"""会话存储模块。

使用标准库 sqlite3 持久化会话、消息与工具执行记录，供 Web 层与引擎共享。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

_DEFAULT_TITLE = "新会话"
_TITLE_MAX_CHARS = 24


def _now() -> str:
    """返回秒级 ISO 8601 时间戳。"""
    return datetime.now().isoformat(timespec="seconds")


class SessionStore:
    """基于 SQLite 的会话存储，支持多线程访问。"""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        if self.db_path.parent and str(self.db_path.parent):
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._init_schema()

    # ------------------------------------------------------------------
    # 初始化与内部工具
    # ------------------------------------------------------------------
    def _init_schema(self) -> None:
        """创建所需数据表（幂等）。"""
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                reasoning TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tool_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                step INTEGER NOT NULL,
                tool_name TEXT NOT NULL,
                arguments_json TEXT NOT NULL,
                result_json TEXT NOT NULL,
                duration_ms INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_messages_session
                ON messages (session_id, id);
            CREATE INDEX IF NOT EXISTS idx_tool_runs_session
                ON tool_runs (session_id, id);
            """
        )
        self._conn.commit()

    @staticmethod
    def _dump_json(value: Any) -> str:
        """把任意对象序列化为 JSON 文本。"""
        return json.dumps(value, ensure_ascii=False, default=str)

    @staticmethod
    def _load_json(text: str) -> Any:
        """反序列化 JSON 文本，失败时原样返回。"""
        try:
            return json.loads(text)
        except (TypeError, ValueError):
            return text

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "title": row["title"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "session_id": row["session_id"],
            "role": row["role"],
            "content": row["content"],
            "reasoning": row["reasoning"],
            "created_at": row["created_at"],
        }

    def _row_to_tool_run(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "session_id": row["session_id"],
            "step": row["step"],
            "tool_name": row["tool_name"],
            "arguments": self._load_json(row["arguments_json"]),
            "result": self._load_json(row["result_json"]),
            "duration_ms": row["duration_ms"],
            "created_at": row["created_at"],
        }

    # ------------------------------------------------------------------
    # 会话操作
    # ------------------------------------------------------------------
    def create_session(self, title: str = _DEFAULT_TITLE) -> dict[str, Any]:
        """新建会话并返回会话信息。"""
        session_id = uuid.uuid4().hex
        timestamp = _now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO sessions (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (session_id, title or _DEFAULT_TITLE, timestamp, timestamp),
            )
            self._conn.commit()
        return {
            "id": session_id,
            "title": title or _DEFAULT_TITLE,
            "created_at": timestamp,
            "updated_at": timestamp,
        }

    def list_sessions(self) -> list[dict[str, Any]]:
        """按更新时间倒序列出全部会话。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, title, created_at, updated_at FROM sessions "
                "ORDER BY updated_at DESC, rowid DESC"
            ).fetchall()
        return [self._row_to_session(row) for row in rows]

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        """获取会话详情，包含消息与工具执行记录；不存在时返回 None。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT id, title, created_at, updated_at FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            message_rows = self._conn.execute(
                "SELECT id, session_id, role, content, reasoning, created_at "
                "FROM messages WHERE session_id = ? ORDER BY id ASC",
                (session_id,),
            ).fetchall()
            tool_rows = self._conn.execute(
                "SELECT id, session_id, step, tool_name, arguments_json, result_json, "
                "duration_ms, created_at FROM tool_runs WHERE session_id = ? ORDER BY id ASC",
                (session_id,),
            ).fetchall()

        session = self._row_to_session(row)
        session["messages"] = [self._row_to_message(item) for item in message_rows]
        session["tool_runs"] = [self._row_to_tool_run(item) for item in tool_rows]
        return session

    def delete_session(self, session_id: str) -> bool:
        """删除会话及其消息、工具记录；返回是否真的删除了会话。"""
        with self._lock:
            cursor = self._conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            deleted = cursor.rowcount > 0
            self._conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM tool_runs WHERE session_id = ?", (session_id,))
            self._conn.commit()
        return deleted

    # ------------------------------------------------------------------
    # 消息与工具记录
    # ------------------------------------------------------------------
    def add_message(
        self,
        session_id: str,
        role: str,
        content: str,
        reasoning: str = "",
    ) -> dict[str, Any]:
        """写入一条消息，并刷新会话更新时间与默认标题。"""
        timestamp = _now()
        content = content or ""
        reasoning = reasoning or ""
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO messages (session_id, role, content, reasoning, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (session_id, role, content, reasoning, timestamp),
            )
            self._conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (timestamp, session_id),
            )
            if role == "user":
                row = self._conn.execute(
                    "SELECT title FROM sessions WHERE id = ?",
                    (session_id,),
                ).fetchone()
                if row is not None and row["title"] == _DEFAULT_TITLE:
                    title = content.strip()[:_TITLE_MAX_CHARS]
                    if title:
                        self._conn.execute(
                            "UPDATE sessions SET title = ? WHERE id = ?",
                            (title, session_id),
                        )
            self._conn.commit()
            message_id = cursor.lastrowid
        return {
            "id": message_id,
            "session_id": session_id,
            "role": role,
            "content": content,
            "reasoning": reasoning,
            "created_at": timestamp,
        }

    def add_tool_run(
        self,
        session_id: str,
        step: int,
        tool_name: str,
        arguments: dict[str, Any],
        result: dict[str, Any],
        duration_ms: int,
    ) -> dict[str, Any]:
        """记录一次工具执行，并刷新会话更新时间。"""
        timestamp = _now()
        arguments_json = self._dump_json(arguments if arguments is not None else {})
        result_json = self._dump_json(result if result is not None else {})
        duration_ms = int(duration_ms)
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO tool_runs (session_id, step, tool_name, arguments_json, "
                "result_json, duration_ms, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (session_id, step, tool_name, arguments_json, result_json, duration_ms, timestamp),
            )
            self._conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?",
                (timestamp, session_id),
            )
            self._conn.commit()
            run_id = cursor.lastrowid
        return {
            "id": run_id,
            "session_id": session_id,
            "step": step,
            "tool_name": tool_name,
            "arguments": arguments if isinstance(arguments, dict) else self._load_json(arguments_json),
            "result": result if isinstance(result, dict) else self._load_json(result_json),
            "duration_ms": duration_ms,
            "created_at": timestamp,
        }

    def close(self) -> None:
        """关闭数据库连接。"""
        with self._lock:
            self._conn.close()
