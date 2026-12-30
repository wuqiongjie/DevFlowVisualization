"""L1 会话持久化单元测试：SQLite 镜像、重启恢复、事务一致性与回收同步。"""
from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import server
from agent.session import SessionStore
from agent.store import SQLiteStore
from tests.test_session import _assert_turn_ranges, _settings, _turn_messages


class SessionPersistenceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "nested" / "sessions.db"

    def _store(self) -> SessionStore:
        store = SessionStore(db_path=self.db_path)
        self.addCleanup(store.close)
        return store

    def _backend(self) -> SQLiteStore:
        backend = SQLiteStore(self.db_path)
        self.addCleanup(backend.close)
        return backend

    async def test_reopen_restores_turns_and_tool_pairs(self):
        store = self._store()
        store.open(_settings())
        s = _settings()
        p = await store.prepare(None, "北京天气", s)
        sid = p.session.id
        msgs = _turn_messages("北京天气", "晴，25 度")
        await store.commit(sid, msgs, user="北京天气", answer="晴，25 度", tools=["get_weather"])
        store.close()

        reopened = self._store()
        reopened.open(s)
        p2 = await reopened.prepare(sid, "那明天呢", s)
        self.assertEqual(p2.turn, 2)
        self.assertEqual(p2.history, msgs)
        ids = [tc["id"] for m in p2.history if m["role"] == "assistant" for tc in (m.get("tool_calls") or [])]
        tool_ids = [m["tool_call_id"] for m in p2.history if m["role"] == "tool"]
        self.assertEqual(ids, tool_ids)
        _assert_turn_ranges(self, reopened, sid, [("北京天气", "晴，25 度")])
        reopened.close()

    async def test_reopen_then_trim_keeps_turn_ranges_aligned(self):
        store = self._store()
        s = _settings(max_history_turns=2)
        store.open(s)
        p = await store.prepare(None, "Q1", s)
        sid = p.session.id
        messages: list[dict] = []
        for i in range(1, 4):
            messages.extend(_turn_messages(f"Q{i}", f"A{i}", call_id=f"call_{i}"))
            await store.commit(sid, messages, user=f"Q{i}", answer=f"A{i}")
        store.close()

        reopened = self._store()
        reopened.open(s)
        p4 = await reopened.prepare(sid, "Q4", s)
        self.assertEqual(p4.turn, 4)
        self.assertEqual(p4.evicted_turns, 1)
        self.assertEqual([m["content"] for m in p4.history if m["role"] == "user"], ["Q2", "Q3"])
        trimmed = messages[p4.trim_start :] + _turn_messages("Q4", "A4", call_id="call_4")
        await reopened.commit(sid, trimmed, user="Q4", answer="A4", trim_start=p4.trim_start, kept_turns=p4.kept_turns)
        _assert_turn_ranges(
            self, reopened, sid, [("Q2", "A2"), ("Q3", "A3"), ("Q4", "A4")]
        )
        reopened.close()

        again = self._store()
        again.open(s)
        _assert_turn_ranges(self, again, sid, [("Q2", "A2"), ("Q3", "A3"), ("Q4", "A4")])
        again.close()

    async def test_rollback_does_not_write_db(self):
        store = self._store()
        s = _settings()
        store.open(s)
        p1 = await store.prepare(None, "Q1", s)
        sid = p1.session.id
        await store.commit(sid, [{"role": "user", "content": "Q1"}, {"role": "assistant", "content": "A1"}],
                           user="Q1", answer="A1")
        before = store._store.load_all()[0]["version"]

        p2 = await store.prepare(sid, "Q2", s)
        store.rollback(sid)
        after = store._store.load_all()[0]["version"]
        self.assertEqual(before, after)
        self.assertEqual(store.get(sid).messages[-1]["content"], "A1")
        store.close()

    async def test_db_failure_keeps_memory_and_releases_lock(self):
        store = self._store()
        s = _settings()
        store.open(s)
        p1 = await store.prepare(None, "Q1", s)
        sid = p1.session.id
        await store.commit(sid, [{"role": "user", "content": "Q1"}, {"role": "assistant", "content": "A1"}],
                           user="Q1", answer="A1")
        before = store.get(sid).messages

        with patch.object(store._store, "upsert", side_effect=sqlite3.OperationalError("disk full")):
            with self.assertRaises(sqlite3.OperationalError):
                await store.commit(sid, [*before, {"role": "user", "content": "Q2"}], user="Q2", answer="A2")
        self.assertFalse(store._is_locked(sid))
        self.assertEqual(store.get(sid).messages, before)
        self.assertEqual(store.get(sid).version, 1)

        p2 = await store.prepare(sid, "Q2 重试", s)
        self.assertEqual(p2.turn, 2)
        store.rollback(sid)
        store.close()

    async def test_reset_deletes_db_row_and_new_id_assigned(self):
        store = self._store()
        s = _settings()
        store.open(s)
        p = await store.prepare(None, "Q1", s)
        sid = p.session.id
        await store.commit(sid, [{"role": "user", "content": "Q1"}, {"role": "assistant", "content": "A1"}],
                           user="Q1", answer="A1")
        self.assertEqual(store._store.count(), 1)

        await store.reset(sid)
        self.assertEqual(store._store.count(), 0)
        self.assertIsNone(store.get(sid))
        p2 = await store.prepare(sid, "Q1", s)
        self.assertNotEqual(p2.session.id, sid)
        store.rollback(p2.session.id)
        store.close()

    async def test_sweep_syncs_ttl_and_lru_to_db(self):
        store = self._store()
        s = _settings(session_ttl_minutes=30, max_sessions=2)
        store.open(s)
        sids = []
        for i in range(3):
            p = await store.prepare(None, f"Q{i}", s)
            await store.commit(p.session.id, [{"role": "user", "content": f"Q{i}"}],
                               user=f"Q{i}", answer=f"A{i}")
            sids.append(p.session.id)
        # 强制三条会话均空闲超过 TTL
        for sess in store._sessions.values():
            sess.updated_at -= 3600
        removed = store.sweep(_settings(session_ttl_minutes=1, max_sessions=2))
        self.assertEqual(removed, 3)
        self.assertEqual(store._store.count(), 0)

        # 再测 LRU：三条均活跃但上限为 2
        for i in range(3):
            p = await store.prepare(None, f"L{i}", s)
            await store.commit(p.session.id, [{"role": "user", "content": f"L{i}"}],
                               user=f"L{i}", answer=f"A{i}")
        removed = store.sweep(_settings(session_ttl_minutes=30, max_sessions=2))
        self.assertEqual(removed, 1)
        self.assertEqual(store._store.count(), 2)
        store.close()

    async def test_server_lifespan_keeps_db_across_restart(self):
        async def noop_start() -> None:
            return None

        async def noop_close() -> None:
            return None

        s = _settings()
        with patch.object(server.mcp_manager, "start", noop_start), \
             patch.object(server.mcp_manager, "close", noop_close), \
             patch.object(server, "session_store", self._store()):
            async with server.lifespan(server.app):
                self.assertEqual(server.session_store.stats(s)["persistence"], "sqlite")
                self.assertEqual(server.session_store.stats(s)["db_path"], "sessions.db")
                p = await server.session_store.prepare(None, "重启前", s)
                sid = p.session.id
                await server.session_store.commit(
                    sid, [{"role": "user", "content": "重启前"}, {"role": "assistant", "content": "已提交"}],
                    user="重启前", answer="已提交",
                )
            async with server.lifespan(server.app):
                p2 = await server.session_store.prepare(sid, "重启后", s)
                self.assertEqual(p2.turn, 2)
                self.assertEqual(p2.history[0]["content"], "重启前")
                server.session_store.rollback(sid)

    async def test_corrupted_row_is_skipped_on_load(self):
        now = time.time()
        backend = self._backend()
        backend.open()
        backend.upsert({"id": "good", "messages": [], "turns": [], "created_at": now, "updated_at": now, "version": 0})
        with backend._conn:
            backend._conn.execute(
                "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?)",
                ("broken", "{not-json", "[]", now, now, 0),
            )
        backend.close()

        store = self._store()
        store.open(_settings())
        self.assertIsNotNone(store.get("good"))
        self.assertIsNone(store.get("broken"))
        store.close()

    async def test_unknown_session_id_creates_new_session(self):
        store = self._store()
        s = _settings()
        store.open(s)
        p = await store.prepare("stale-id-from-restart", "Q1", s)
        self.assertNotEqual(p.session.id, "stale-id-from-restart")
        self.assertEqual(p.turn, 1)
        store.rollback(p.session.id)
        store.close()

    async def test_memory_mode_stats_and_no_db_file(self):
        store = SessionStore()
        s = _settings()
        stats = store.stats(s)
        self.assertEqual(stats["persistence"], "memory")
        self.assertIsNone(stats["db_path"])
        p = await store.prepare(None, "Q1", s)
        await store.commit(p.session.id, [{"role": "user", "content": "Q1"}], user="Q1", answer="A1")
        self.assertFalse(self.db_path.exists())

    async def test_concurrent_same_session_writes_serialize(self):
        store = self._store()
        s = _settings()
        store.open(s)
        p = await store.prepare(None, "Q1", s)
        sid = p.session.id
        await store.commit(sid, [{"role": "user", "content": "Q1"}], user="Q1", answer="A1")

        async def writer(idx: int) -> None:
            prep = await store.prepare(sid, f"Q{idx}", s)
            msgs = store.get(sid).messages + [{"role": "user", "content": f"Q{idx}"}]
            await store.commit(sid, msgs, user=f"Q{idx}", answer=f"A{idx}")

        await asyncio.gather(writer(2), writer(3))
        self.assertEqual(store.get(sid).version, 3)
        self.assertEqual(store._store.count(), 1)
        reopened = self._store()
        reopened.open(s)
        self.assertEqual(reopened.get(sid).version, 3)
        reopened.close()
        store.close()

    def test_frontend_persists_session_id(self):
        html = Path(__file__).resolve().parent.parent / "index.html"
        text = html.read_text(encoding="utf-8")
        for token in ("devflow.session_id", "loadSavedSessionId", "saveSessionId", "metaPersist"):
            self.assertIn(token, text)
        with tempfile.TemporaryDirectory() as tmp:
            sample = Path(tmp) / "sessions.db"
            backend = SQLiteStore(sample)
            backend.open()
            try:
                backend.upsert({"id": "s1", "messages": [], "turns": [],
                                "created_at": time.time(), "updated_at": time.time(), "version": 0})
                self.assertEqual(backend.count(), 1)
                self.assertEqual(backend.load_all()[0]["id"], "s1")
            finally:
                backend.close()
