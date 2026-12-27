"""单进程多线程会话库。回合占用与删除互斥，数据库锁不跨越网络请求。"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

_DEFAULT_TITLE = "新会话"
_SCHEMA_VERSION = 2


class SessionBusy(RuntimeError):
    """该会话已有未结束的回合。"""


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _claim_database(path: Path) -> int | None:
    """先取得进程锁，再恢复中断回合。SQLite 备份连接仍可正常读取主库。"""
    if str(path) == ":memory:":
        return None
    lock = path.with_name(path.name + ".lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        raise RuntimeError("无法独占会话库，请确认没有其他 OpsAgent 服务正在使用该库") from exc
    return fd


class SessionStore:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._active: dict[str, threading.Event] = {}
        self._closing = False
        self._lock_fd = _claim_database(self.db_path)
        try:
            self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._init_schema()
        except BaseException:
            self.close()
            raise

    def _init_schema(self) -> None:
        """旧库以事务重建子表，完整保留原 ID；异常中止会回滚全部 DDL。"""
        db = self._conn
        with db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > _SCHEMA_VERSION:
                raise RuntimeError("数据库版本高于当前程序，请使用匹配版本")
            db.execute("""CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY, title TEXT NOT NULL,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS turns (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                status TEXT NOT NULL CHECK(status IN ('running','completed','failed','cancelled')),
                provider TEXT NOT NULL, model TEXT NOT NULL,
                created_at TEXT NOT NULL, ended_at TEXT, UNIQUE(session_id,id))""")
            for table, columns in (
                ("messages", "role TEXT NOT NULL, content TEXT NOT NULL, reasoning TEXT NOT NULL DEFAULT ''"),
                ("tool_runs", "step INTEGER NOT NULL, tool_name TEXT NOT NULL, arguments_json TEXT NOT NULL,"
                              " result_json TEXT NOT NULL, duration_ms INTEGER NOT NULL"),
            ):
                old = [r["name"] for r in db.execute(f"PRAGMA table_info({table})")]
                migrate = bool(old) and "turn_id" not in old
                if migrate:
                    db.execute(f"ALTER TABLE {table} RENAME TO legacy_{table}")
                db.execute(f"""CREATE TABLE IF NOT EXISTS {table} (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                    turn_id TEXT, {columns}, created_at TEXT NOT NULL,
                    FOREIGN KEY(session_id,turn_id) REFERENCES turns(session_id,id) ON DELETE CASCADE)""")
                if migrate:
                    # 不把旧版删除竞态产生的孤立记录重新暴露给控制台。
                    names = ",".join('"' + name.replace('"', '""') + '"' for name in old)
                    live = "EXISTS (SELECT 1 FROM sessions s WHERE s.id=l.session_id)"
                    db.execute(f"INSERT INTO {table} ({names}) SELECT {names} FROM legacy_{table} l WHERE {live}")
                    if db.execute(f"SELECT 1 FROM legacy_{table} l WHERE NOT {live} LIMIT 1").fetchone():
                        db.execute(f"CREATE TABLE detached_{table} AS SELECT * FROM legacy_{table} l WHERE NOT {live}")
                    db.execute(f"DROP TABLE legacy_{table}")
                db.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_session ON {table}(session_id,id)")
                db.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_turn ON {table}(session_id,turn_id)")
            if version != _SCHEMA_VERSION and db.execute("PRAGMA foreign_key_check").fetchone():
                raise RuntimeError("会话库升级校验失败")
            db.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
            # 单库只由一个服务进程持有，启动时标记上次异常终止的回合。
            db.execute("UPDATE turns SET status='failed',ended_at=? WHERE status='running'", (_now(),))

    @contextmanager
    def reserve(self, session_id: str) -> Iterator[threading.Event]:
        with self._lock:
            if self._closing or session_id in self._active:
                raise SessionBusy("该会话正在分析或服务正在关闭")
            if not self._conn.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone():
                raise ValueError("会话不存在")
            stop = self._active[session_id] = threading.Event()
        try:
            yield stop
        finally:
            with self._lock:
                self._active.pop(session_id, None)

    def cancel_all(self) -> None:
        with self._lock:
            self._closing = True
            for stop in self._active.values():
                stop.set()

    def create_session(self, title: str = _DEFAULT_TITLE) -> dict[str, Any]:
        now = _now()
        data = dict(id=uuid.uuid4().hex, title=title or _DEFAULT_TITLE, created_at=now, updated_at=now)
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO sessions(id,title,created_at,updated_at) VALUES(:id,:title,:created_at,:updated_at)", data
            )
        return data

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT id,title,created_at,updated_at FROM sessions ORDER BY updated_at DESC,rowid DESC"
            )]

    def recent_messages(self, session_id: str, limit: int = 16) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("""
                SELECT m.role,substr(m.content,1,8192) AS content FROM messages m
                LEFT JOIN turns t ON t.id=m.turn_id
                WHERE m.session_id=? AND (m.turn_id IS NULL OR t.status='completed')
                ORDER BY m.id DESC LIMIT ?""", (session_id, limit)).fetchall()
        return [dict(r) for r in reversed(rows)]

    @staticmethod
    def _tool_run(row: sqlite3.Row) -> dict[str, Any]:
        run = dict(row)
        for key in ("arguments", "result"):
            raw = run.pop(key + "_json")
            try:
                run[key] = json.loads(raw)
            except (ValueError, RecursionError):
                run[key] = raw
        return run

    def get_session(self, session_id: str, *, before: int | None = None,
                    limit: int | None = None) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            if row is None:
                return None
            rows = self._conn.execute("""
                SELECT m.*,t.status AS turn_status,t.provider,t.model FROM messages m
                LEFT JOIN turns t ON t.id=m.turn_id WHERE m.session_id=? AND m.id < ?
                ORDER BY m.id DESC LIMIT ?""",
                (session_id, before if before is not None else 2**63 - 1, limit + 1 if limit else -1),
            ).fetchall()
            more = bool(limit and len(rows) > limit)
            if more:
                rows.pop()
                # 以完整回合分页，避免工具卡片在分页交界重复显示。
                if len(rows) > 1 and rows[-1]["role"] == "assistant" and rows[-1]["turn_id"]:
                    rows.pop()
            messages = [dict(r) for r in reversed(rows)]
            if limit is None:
                runs = self._conn.execute("SELECT * FROM tool_runs WHERE session_id=? ORDER BY id",
                                          (session_id,)).fetchall()
            else:
                ids = list({m["turn_id"] for m in messages if m["turn_id"]})
                marks = ",".join("?" for _ in ids) or "NULL"
                runs = self._conn.execute(
                    f"SELECT * FROM tool_runs WHERE session_id=? AND turn_id IN ({marks}) ORDER BY id",
                    (session_id, *ids)).fetchall()
                if not more:
                    runs = self._conn.execute(
                        "SELECT * FROM tool_runs WHERE session_id=? AND turn_id IS NULL ORDER BY id",
                        (session_id,)).fetchall() + runs
        return {**dict(row), "messages": messages, "tool_runs": [self._tool_run(r) for r in runs],
                "has_more": more, "before": messages[0]["id"] if messages and more else None}

    def delete_session(self, session_id: str) -> bool:
        with self._lock, self._conn:
            if session_id in self._active:
                raise SessionBusy("请先停止本轮分析")
            return self._conn.execute("DELETE FROM sessions WHERE id=?", (session_id,)).rowcount > 0

    def _insert_message(self, session_id: str, role: str, content: str,
                        reasoning: str, turn_id: str | None) -> dict[str, Any]:
        now = _now()
        data = dict(session_id=session_id, role=role, content=content, reasoning=reasoning,
                    created_at=now, turn_id=turn_id)
        cursor = self._conn.execute("""
            INSERT INTO messages(session_id,role,content,reasoning,created_at,turn_id)
            VALUES(:session_id,:role,:content,:reasoning,:created_at,:turn_id)""", data)
        self._conn.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now, session_id))
        if role == "user" and content.strip():
            self._conn.execute("UPDATE sessions SET title=? WHERE id=? AND title=?",
                               (content.strip()[:24], session_id, _DEFAULT_TITLE))
        return {"id": cursor.lastrowid, **data}

    def add_message(self, session_id: str, role: str, content: str, reasoning: str = "") -> dict[str, Any]:
        with self._lock, self._conn:
            return self._insert_message(session_id, role, content, reasoning, None)

    def begin_turn(self, session_id: str, message: str, provider: str, model: str) -> str:
        turn_id = uuid.uuid4().hex
        with self._lock, self._conn:
            self._conn.execute("""
                INSERT INTO turns(id,session_id,status,provider,model,created_at)
                VALUES(?,?,'running',?,?,?)""", (turn_id, session_id, provider, model, _now()))
            self._insert_message(session_id, "user", message, "", turn_id)
        return turn_id

    def end_turn(self, session_id: str, turn_id: str, status: str,
                 answer: str = "", reasoning: str = "") -> None:
        with self._lock, self._conn:
            changed = self._conn.execute(
                "UPDATE turns SET status=?,ended_at=? WHERE session_id=? AND id=? AND status='running'",
                (status, _now(), session_id, turn_id)).rowcount
            if not changed:
                raise ValueError("回合状态错误")
            if status == "completed":
                self._insert_message(session_id, "assistant", answer, reasoning, turn_id)

    def add_tool_run(self, session_id: str, step: int, tool_name: str, arguments: dict[str, Any],
                     result: dict[str, Any], duration_ms: int, *, turn_id: str | None = None) -> dict[str, Any]:
        now = _now()
        args = json.dumps(arguments, ensure_ascii=False, default=str, allow_nan=False)
        obs = json.dumps(result, ensure_ascii=False, default=str, allow_nan=False)
        with self._lock, self._conn:
            cursor = self._conn.execute("""
                INSERT INTO tool_runs(session_id,turn_id,step,tool_name,arguments_json,result_json,duration_ms,created_at)
                VALUES(?,?,?,?,?,?,?,?)""", (session_id, turn_id, step, tool_name, args, obs, duration_ms, now))
            self._conn.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now, session_id))
        return dict(id=cursor.lastrowid, session_id=session_id, turn_id=turn_id, step=step,
                    tool_name=tool_name, arguments=arguments, result=result, duration_ms=duration_ms, created_at=now)

    def healthy(self) -> bool:
        with self._lock:
            try:
                self._conn.execute("SELECT id FROM sessions LIMIT 1").fetchone()
                return not self._closing
            except sqlite3.Error:
                return False

    def close(self) -> None:
        with self._lock:
            try:
                if hasattr(self, "_conn"):
                    self._conn.close()
            finally:
                if self._lock_fd is not None:
                    # 关闭描述符即可释放，保留空的锁文件以免新旧进程锁在不同文件上。
                    os.close(self._lock_fd)
                    self._lock_fd = None
