"""回合占用、事务恢复、证据作用域和多步网关切换的集成回归。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from agent import AgentEngine, LLMClient, LLMConfig, LLMResponse, SessionStore, ToolCall
from agent.storage import SessionBusy
from agent.tools import ToolRegistry, ToolSpec, build_default_registry

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"


def call(name, **args):
    return LLMResponse(tool_calls=[ToolCall("duplicate", name, args)])


class MigrationTest(unittest.TestCase):
    def test_second_instance_cannot_recover_a_live_turn(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "live.db"
            with closing(SessionStore(path)) as primary:
                sid = primary.create_session()["id"]
                turn = primary.begin_turn(sid, "测试", "local", "model")
                with self.assertRaisesRegex(RuntimeError, "独占会话库"):
                    with closing(SessionStore(path)):
                        self.fail("不应启动第二个实例")
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
                    self.assertEqual(reader.execute("SELECT status FROM turns").fetchone()[0], "running")
                primary.end_turn(sid, turn, "completed", "完成")
            with closing(SessionStore(path)) as reopened:
                self.assertEqual(reopened.get_session(sid)["messages"][-1]["turn_status"], "completed")

    def test_previous_schema_with_orphans_and_wal_reopens_without_data_loss(self):
        with tempfile.TemporaryDirectory() as temp:
            db_path = Path(temp) / "legacy.db"
            with closing(sqlite3.connect(db_path)) as db:
                db.executescript("""
                    PRAGMA journal_mode=WAL;
                    CREATE TABLE sessions(id TEXT PRIMARY KEY,title TEXT,created_at TEXT,updated_at TEXT);
                    CREATE TABLE messages(id INTEGER PRIMARY KEY,session_id TEXT,role TEXT,content TEXT,
                                          reasoning TEXT,created_at TEXT);
                    CREATE TABLE tool_runs(id INTEGER PRIMARY KEY,session_id TEXT,step INTEGER,
                                tool_name TEXT,arguments_json TEXT,result_json TEXT,duration_ms INTEGER,created_at TEXT);
                    CREATE INDEX idx_messages_session ON messages(session_id,id);
                    CREATE INDEX idx_tool_runs_session ON tool_runs(session_id,id);
                    INSERT INTO sessions VALUES ('S','旧会话','a','a');
                    INSERT INTO messages VALUES (9,'S','user','用户消息','','a');
                    INSERT INTO messages VALUES (10,'gone','assistant','已脱离会话','','b');
                    INSERT INTO tool_runs VALUES (7,'S',1,'test','{}','{"ok":true}',10,'b');
                """)
            with closing(SessionStore(db_path)) as store:
                self.assertEqual(store.get_session("S")["messages"][0]["id"], 9)
                self.assertEqual(store.get_session("S")["tool_runs"][0]["id"], 7)
                self.assertIsNone(store.get_session("gone"))
                store.begin_turn("S", "模拟中途关机", "local", "test")
            with closing(SessionStore(db_path)) as reopened:
                self.assertEqual(reopened.get_session("S")["messages"][-1]["turn_status"], "failed")
                self.assertEqual(reopened._conn.execute("SELECT id FROM detached_messages").fetchone()[0], 10)
                self.assertEqual(reopened._conn.execute("PRAGMA foreign_key_check").fetchall(), [])
                reopened.delete_session("S")
                for table in ("messages", "turns", "tool_runs"):
                    self.assertEqual(reopened._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)

    def test_migration_ddl_is_atomic_when_source_schema_is_incompatible(self):
        with tempfile.TemporaryDirectory() as temp:
            db_path = Path(temp) / "legacy.db"
            with closing(sqlite3.connect(db_path)) as db:
                db.executescript("CREATE TABLE messages(id INTEGER, session_id TEXT, unknown_column TEXT);"
                                 "INSERT INTO messages VALUES (1,'s','keep');")
            with self.assertRaises(sqlite3.DatabaseError):
                SessionStore(db_path)
            with closing(sqlite3.connect(db_path)) as db:
                self.assertEqual(db.execute("SELECT unknown_column FROM messages").fetchone()[0], "keep")
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)


class TurnTest(unittest.TestCase):
    def setUp(self):
        self.store = SessionStore(":memory:")
        self.addCleanup(self.store.close)
        self.sid = self.store.create_session()["id"]
        self.llm = Mock()
        self.reg = ToolRegistry()
        self.reg.register(ToolSpec("check", "测试", {}, lambda _: {"safe": True}))
        self.engine = AgentEngine(self.llm, self.reg, self.store)

    def test_one_active_turn_and_parallel_other_session(self):
        started, release = threading.Event(), threading.Event()

        def wait(messages, **kwargs):
            if messages[-1]["content"] == "first":
                started.set()
                self.assertTrue(release.wait(3))
            return LLMResponse(content="ok")

        self.llm.chat.side_effect = wait
        other = self.store.create_session()["id"]
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(self.engine.run_turn, self.sid, "first")
            try:
                self.assertTrue(started.wait(2))
                with self.assertRaises(SessionBusy):
                    self.engine.run_turn(self.sid, "second")
                with self.assertRaises(SessionBusy):
                    self.store.delete_session(self.sid)
                self.assertEqual(self.engine.run_turn(other, "third")["answer"], "ok")
            finally:
                release.set()
            self.assertEqual(first.result(2)["answer"], "ok")
        self.assertEqual(len(self.store.get_session(self.sid)["messages"]), 2)

    def test_write_transaction_rolls_back_before_other_commit(self):
        db = self.store._conn
        db.execute("""CREATE TRIGGER fail_update BEFORE UPDATE ON sessions
                      BEGIN SELECT RAISE(ABORT,'simulated'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.add_message(self.sid, "user", "must disappear")
        self.assertFalse(db.in_transaction)
        self.store.create_session()
        self.assertFalse(self.store.get_session(self.sid)["messages"])

    def test_failed_turn_is_visible_but_not_replayed(self):
        self.llm.chat.side_effect = [RuntimeError("offline"), LLMResponse(content="正常")]
        with self.assertRaises(RuntimeError):
            self.engine.run_turn(self.sid, "失败的问题")
        self.engine.run_turn(self.sid, "新问题")
        sent = self.llm.chat.call_args.args[0]
        self.assertEqual([m["content"] for m in sent if m["role"] == "user"], ["新问题"])
        self.assertEqual(self.store.get_session(self.sid)["messages"][0]["turn_status"], "failed")

    def test_cancel_during_tool_call_does_not_start_tool(self):
        self.llm.chat.return_value = call("check")
        with self.store.reserve(self.sid) as stop, patch.object(self.reg, "execute") as execute:
            result = self.engine.run_turn(
                self.sid, "cancel", reservation=stop,
                on_event=lambda e: stop.set() if e["type"] == "tool_call" else None,
            )
            self.assertTrue(result["cancelled"])
            execute.assert_not_called()
        self.assertEqual(self.store.get_session(self.sid)["messages"][0]["turn_status"], "cancelled")

    def test_configuration_is_pinned_for_both_model_requests(self):
        client = LLMClient(LLMConfig())
        observed = []

        def respond(*args, cfg, **kwargs):
            observed.append((cfg.provider, cfg.model))
            if len(observed) == 1:
                client.update_config(model="changed")
                return call("check")
            return LLMResponse(content="ok")

        with patch.object(client, "chat", side_effect=respond):
            engine = AgentEngine(client, self.reg, self.store)
            engine.run_turn(self.sid, "first")
            engine.run_turn(self.sid, "next")
        self.assertEqual(observed[0], observed[1])
        self.assertEqual(observed[2], ("local", "changed"))

    def test_large_batch_round_trip_uses_reference_and_cannot_replay(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            rows = (SAMPLE_DIR / "endpoint_alerts.jsonl").read_text("utf-8-sig").splitlines()
            (root / "batch.jsonl").write_text("\n".join((rows * 42)[:500]), encoding="utf-8")
            engine = AgentEngine(self.llm, build_default_registry([root]), self.store)
            refs = []

            def respond(messages, **kwargs):
                if messages[-1]["role"] == "user":
                    return call("parse_security_alerts", file_path="batch.jsonl")
                body = messages[-1]["content"]
                self.assertLessEqual(len(body), 4000)
                data = json.loads(body)["result"]
                self.assertEqual((data["total_alerts"], data["open_count"], data["outbound_count"]),
                                 (500, 291, 125))
                refs.append(data["result_id"])
                return call("generate_incident_report", title="值班", result_id=refs[0])

            events = []
            self.llm.chat.side_effect = respond
            answer = engine.run_turn(self.sid, "统计并出报告", events.append)["answer"]
            for count in ("500", "291", "125"):
                self.assertIn(count, answer)
            ids = [e["id"] for e in events if e["type"] == "tool_call"]
            self.assertEqual(len(set(ids)), 2)
            self.assertEqual(self.llm.chat.call_count, 2)
            for run in self.store.get_session(self.sid)["tool_runs"]:
                self.assertNotIn("summary_data", run["arguments"])
            for session in (self.sid, self.store.create_session()["id"]):
                self.llm.chat.side_effect = [
                    call("generate_incident_report", title="值班", result_id=refs[0]),
                    LLMResponse(content="需要重新解析"),
                ]
                engine.run_turn(session, "另一回合")
                self.assertFalse(self.store.get_session(session)["tool_runs"][-1]["result"]["ok"])

    def test_history_pages_preserve_turn_boundaries(self):
        for i in range(7):
            self.llm.chat.side_effect = [call("check"), LLMResponse(content=f"第{i}轮")]
            self.engine.run_turn(self.sid, "历史分页")
        cursor = None
        seen = []
        for _ in range(10):
            page = self.store.get_session(self.sid, limit=5, before=cursor)
            page_ids = {m["turn_id"] for m in page["messages"]}
            self.assertEqual(len(page_ids) * 2, len(page["messages"]))
            self.assertEqual({run["turn_id"] for run in page["tool_runs"]}, page_ids)
            seen.extend(page_ids)
            if not page["has_more"]:
                break
            cursor = page["before"]
        self.assertEqual(len(seen), 7)
        self.assertEqual(len(set(seen)), 7)
