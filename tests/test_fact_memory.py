"""L2 跨会话事实记忆单元测试：Schema 迁移、混合召回、生命周期解耦、异步抽取护栏、REST CRUD。

全部 mock LLM（不访问真实 DeepSeek），使用临时目录自建 SQLiteStore / MemoryManager，
不依赖全局持久化单例或本机 .env 状态。
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import sqlite3
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from agent import server
from agent.config import get_settings
from agent.deepseek import DeepSeekClient, DeepSeekError
from agent.memory import MemoryManager
from agent.runner import run_agent
from agent.session import SessionStore
from agent.store import SCHEMA_VERSION, SQLiteStore


def _settings(**overrides):
    base = {
        "memory_enabled": True,
        "memory_top_k": 5,
        "memory_max_chars": 2000,
        "memory_max_items": 500,
        "memory_extract_timeout": 30.0,
        "session_trim_enabled": False,
    }
    base.update(overrides)
    return replace(get_settings(), **base)


def _fake_stream(answer: str = "好的回答", capture: list | None = None):
    async def fake_stream(_self, messages, tools=None):
        if capture is not None:
            capture.append(copy.deepcopy(messages))
        yield {"type": "delta", "content": answer}
        yield {
            "type": "usage",
            "usage": {"prompt_tokens": 20, "completion_tokens": 10},
            "model": "fake",
        }

    return fake_stream


def _chat_ok(ops: list[dict], usage: dict | None = None):
    async def fake_chat(self, messages, tools=None, thinking=None, json_mode=False):
        fake_chat.calls.append({"messages": messages, "thinking": thinking, "json_mode": json_mode})
        return {
            "answer": json.dumps({"ops": ops}, ensure_ascii=False),
            "usage": usage or {"prompt_tokens": 100, "completion_tokens": 20},
            "reasoning": "",
            "tool_calls": [],
            "model": "fake",
        }

    fake_chat.calls = []
    return fake_chat


class FactMemoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / "data" / "sessions.db"
        patcher = patch.dict(os.environ, {
            "SESSION_PERSISTENCE": "disabled",
            "SESSION_TRIM_ENABLED": "false",
            "MEMORY_ENABLED": "disabled",
            "DEFAULT_TONE_ID": "default",
            "MEMORY_EXTRACT_TIMEOUT": "30",
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        self._backends: list[SQLiteStore] = []

    def tearDown(self) -> None:
        for b in self._backends:
            b.close()

    def _backend(self, path: Path | None = None, *, open_it: bool = True) -> SQLiteStore:
        b = SQLiteStore(path or self.db_path)
        if open_it:
            b.open()
        self._backends.append(b)
        return b

    def _pair_store(self, s=None):
        s = s or _settings()
        backend = self._backend()
        ss = SessionStore(store=backend, persist_sessions=True)
        ss.open(s)
        self.addCleanup(ss.close)
        mm = MemoryManager(backend, enabled=True, settings=s)
        self.addCleanup(lambda: asyncio.run(mm.drain()) if mm._tasks else None)
        return backend, ss, mm

    # 1. Schema v1 -> v2 迁移保留 sessions
    async def test_schema_migrates_v1_to_v2_keeps_sessions(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path))
        now = time.time()
        conn.executescript(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY, messages TEXT NOT NULL, turns TEXT NOT NULL,
                created_at REAL NOT NULL, updated_at REAL NOT NULL, version INTEGER NOT NULL DEFAULT 0
            );
            PRAGMA user_version = 1;
            """
        )
        conn.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?)",
            ("legacy-s1", json.dumps([{"role": "user", "content": "旧问题"}]), "[]", now, now, 3),
        )
        conn.commit()
        conn.close()

        backend = self._backend()
        version = backend._conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, 2)
        self.assertEqual(SCHEMA_VERSION, 2)
        rows = backend.load_all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], "legacy-s1")
        self.assertEqual(rows[0]["version"], 3)
        self.assertEqual(rows[0]["messages"][0]["content"], "旧问题")
        names = {
            r[0] for r in backend._conn.execute(
                "SELECT name FROM sqlite_master WHERE name IN ('memories', 'memories_fts', 'memory_meta')"
            ).fetchall()
        }
        self.assertEqual(names, {"memories", "memories_fts", "memory_meta"})
        # source_session 无 FOREIGN KEY 约束
        self.assertEqual(backend._conn.execute("PRAGMA foreign_key_list(memories)").fetchall(), [])

    # 2. L2 独立于 SESSION_PERSISTENCE 工作
    async def test_memory_enabled_without_session_persistence(self):
        backend = self._backend()
        s = _settings(session_persistence=False, memory_enabled=True)
        ss = SessionStore(store=backend, persist_sessions=False)
        ss.open(s)
        mm = MemoryManager(backend, enabled=True, settings=s)
        self.assertFalse(ss.persistent)
        self.assertEqual(backend.count(), 0)

        mm.create_memory(content="用户的编辑器是 Neovim", kind="preference")
        recall = mm.recall("编辑器用哪个？", settings=s)
        self.assertEqual(len(recall["items"]), 1)

        with patch.dict(os.environ, {"MEMORY_ENABLED": "enabled", "SESSION_PERSISTENCE": "disabled"}), \
             patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream("用 Neovim")):
            ss.open(s)
            p = await ss.prepare(None, "编辑器用哪个？", s)
            async for kind, data in run_agent("编辑器用哪个？", history=p.history):
                if kind == "commit":
                    await ss.commit(p.session.id, data["messages"], user="编辑器用哪个？", answer=data["answer"])
            self.assertEqual(len(ss.get(p.session.id).messages), 2)
        self.assertEqual(backend.count(), 0, "L1 关闭时不应写 sessions 表")
        ss.close()
        self.assertTrue(backend.opened, "SessionStore.close 不应关闭共享连接")

    # 3. 中文 2 字与 3 字词召回
    async def test_recall_chinese_two_char_and_three_char(self):
        backend, _ss, mm = self._pair_store()
        mm.create_memory(content="用户喝咖啡偏好冰美式，不加糖", kind="preference")
        # 更新 keywords 验证关键词权重
        mid = mm.list_memories()[0]["id"]
        backend.update_memory(mid, {"keywords": "咖啡 冰美式"})

        r2 = mm.recall("咖啡怎么喝比较好")
        self.assertEqual(len(r2["items"]), 1, f"2 字词咖啡应召回：{r2}")
        self.assertIn("冰美式", r2["memory_block"])

        r3 = mm.recall("冰美式苦不苦")
        self.assertEqual(len(r3["items"]), 1, "3 字词冰美式应通过 trigram 召回")

        none = mm.recall("黑洞熵与量子引力有什么关系")
        self.assertEqual(none["items"], [])
        self.assertEqual(none["hit_count"], 0)
        row = mm.list_memories()[0]
        self.assertGreaterEqual(row["hit_count"], 2)
        self.assertIsNotNone(row["last_used_at"])

    # 4. Top-K / 字符预算与置顶优先级
    async def test_recall_budget_and_pinned_priority(self):
        backend, _ss, mm = self._pair_store()
        pinned_content = "硬约束：部署必须内网审批。" + "规" * 190  # 205 字左右
        mm.create_memory(content=pinned_content, kind="project", pinned=True)
        long_id = mm.store.insert_memory({
            "content": "咖啡知识" + "甲" * 160,
            "kind": "fact",
            "keywords": "咖啡",
        })["id"]
        short_id = mm.store.insert_memory({
            "content": "咖啡少糖",
            "kind": "preference",
            "keywords": "咖啡",
        })["id"]

        r = mm.recall("咖啡相关建议", top_k=2, max_chars=300)
        self.assertTrue(r["items"][0]["pinned"], "置顶记录应排在最前")
        contents = [it["content"] for it in r["items"]]
        self.assertIn(mm.store.get_memory(short_id)["content"], contents)
        self.assertNotIn(mm.store.get_memory(long_id)["content"], contents)
        self.assertLessEqual(r["chars"], 300)
        self.assertEqual(r["hit_count"], 3)

        r_top1 = mm.recall("咖啡相关建议", top_k=1, max_chars=2000)
        self.assertEqual(len(r_top1["items"]), 1)
        self.assertTrue(r_top1["items"][0]["pinned"])

    # 5. 跨 reset / sweep / 重启存活
    async def test_memory_survives_session_reset_sweep_and_restart(self):
        backend, ss, mm = self._pair_store()
        s = _settings(session_ttl_minutes=1)
        row = backend.insert_memory({
            "content": "用户常用终端是 PowerShell",
            "kind": "preference",
            "source_session": None,
        })
        p1 = await ss.prepare(None, "第一条", s)
        sid1 = p1.session.id
        backend.update_memory(row["id"], {"content": "用户常用终端是 PowerShell 7"})
        await ss.commit(sid1, [{"role": "user", "content": "第一条"}, {"role": "assistant", "content": "答1"}],
                        user="第一条", answer="答1")
        # 手动把记忆来源关联到 sid1 验证无外键
        backend._conn.execute("UPDATE memories SET source_session = ? WHERE id = ?", (sid1, row["id"]))
        backend._conn.commit()

        await ss.reset(sid1)
        self.assertIsNone(ss.get(sid1))
        self.assertEqual(backend.count(), 0)
        self.assertEqual(len(mm.list_memories()), 1)

        p2 = await ss.prepare(None, "第二条", s)
        sid2 = p2.session.id
        await ss.commit(sid2, [{"role": "user", "content": "第二条"}], user="第二条", answer="答2")
        ss.get(sid2).updated_at = time.time() - 7200
        removed = ss.sweep(s)
        self.assertGreaterEqual(removed, 1)
        self.assertEqual(backend.count(), 0)
        self.assertEqual(len(mm.list_memories()), 1)

        ss.close()
        backend.close()
        reopened_backend = self._backend()
        reopened_mm = MemoryManager(reopened_backend, enabled=True, settings=s)
        r = reopened_mm.recall("我用什么终端", settings=s)
        self.assertEqual(len(r["items"]), 1)
        self.assertEqual(r["items"][0]["source_session"], sid1)

    # 6. commit 剥离记忆+语气 system 且区间对齐、Span 与真实请求一致
    async def test_commit_strips_memory_and_tone_and_keeps_turn_ranges(self):
        backend = self._backend()
        mm = MemoryManager(backend, enabled=True)
        mm.create_memory(content="用户喝咖啡只喝冰美式", kind="preference")
        ss = SessionStore()  # 纯内存会话即可验证 SessionStore.messages 纯净
        capture: list = []
        with patch.object(server, "session_store", ss), \
             patch.object(server, "memory_manager", mm), \
             patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream("拿铁也不错", capture)), \
             patch("agent.deepseek.DeepSeekClient.chat", _chat_ok([])):
            events_all = []
            r1_sid = None
            async for kind, data in server._chat_events("咖啡推荐", None, tone_id="concise"):
                if kind == "span":
                    events_all.append(data["event"])
                if kind == "done":
                    r1_sid = data["session_id"]
            self.assertIsNotNone(r1_sid)
            # 第二轮在裁剪开启下继续验证区间
            with patch.dict(os.environ, {"SESSION_TRIM_ENABLED": "true", "MAX_HISTORY_TURNS": "1"}):
                async for kind, data in server._chat_events("继续聊咖啡", r1_sid, tone_id="concise"):
                    if kind == "span":
                        events_all.append(data["event"])
            await mm.drain(timeout=2.0)

        sess = ss.get(r1_sid)
        self.assertTrue(sess.messages)
        self.assertNotIn("system", [m["role"] for m in sess.messages])
        for t in sess.turns:
            seg = sess.messages[t.start:t.end]
            self.assertEqual(seg[0]["role"], "user")
            self.assertEqual(seg[-1]["role"], "assistant")
            self.assertEqual(seg[0]["content"], t.user)
            self.assertEqual(seg[-1]["content"], t.answer)

        ctx_spans = [e for e in events_all if e["node"] == "context" and e["title"].startswith("组装上下文")]
        self.assertEqual(len(ctx_spans), 2)
        self.assertIn("1 条 system 记忆 + 1 条 system 语气 + ", ctx_spans[0]["title"])
        llm_finals = [e for e in events_all if e["node"] == "llm" and not e.get("active")]
        for ctx, llm in zip(ctx_spans, llm_finals):
            self.assertEqual(ctx["payload"]["input"]["messages"], llm["payload"]["input"]["messages"])
            self.assertEqual(llm["payload"]["input"]["messages"][0]["role"], "system")
            self.assertIn("【长期记忆】", llm["payload"]["input"]["messages"][0]["content"])
            from agent.presets import TONE_PRESETS
            self.assertEqual(llm["payload"]["input"]["messages"][1]["content"], TONE_PRESETS["concise"].system)
        # 后台抽取空 ops 不新增记忆
        self.assertEqual(mm.stats()["count"], 1)

    # 7. Span 顺序与 kind（含无命中 Span）
    async def test_span_order_and_kind(self):
        backend = self._backend()
        mm = MemoryManager(backend, enabled=True)
        recall = mm.recall("咖啡", top_k=5, max_chars=2000)
        spans = []
        with patch.dict(os.environ, {"DEFAULT_TONE_ID": "default"}), \
             patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream()):
            async for kind, data in run_agent("咖啡", memory_recall=recall):
                if kind == "span" and not data["event"].get("active"):
                    spans.append(data["event"])
        self.assertEqual([e["node"] for e in spans[:4]], ["user", "memory:recall", "context", "llm"])
        self.assertEqual([e["seq"] for e in spans[:4]], [1, 2, 3, 4])
        mem_ev = spans[1]
        self.assertEqual(mem_ev["kind"], "memory")
        self.assertEqual(mem_ev["node"], "memory:recall")
        self.assertNotIn("active", mem_ev)
        self.assertNotIn("span", mem_ev, "记忆召回 Span 不应携带模型 token/费用指标")
        self.assertEqual(mem_ev["payload"]["output"]["hit_count"], 0)

    # 8. 抽取成功、去重与 UPDATE、计量独立与 FTS 同步
    async def test_extract_success_and_dedupe_update(self):
        backend = self._backend()
        mm = MemoryManager(backend, enabled=True, settings=_settings())
        existing = mm.create_memory(content="用户喝咖啡", kind="preference")
        backend.update_memory(existing["id"], {"keywords": "旧关键词xyz"})
        old_id = existing["id"]

        fake_chat = _chat_ok([
            {"op": "ADD", "kind": "project", "content": "用户的后端项目位于 E:/DevFlowVisualization", "keywords": ["FastAPI"]},
            {"op": "UPDATE", "id": old_id, "kind": "preference", "content": "用户喝咖啡只喝冰美式", "keywords": ["冰美式"]},
        ])
        local_sessions = SessionStore()
        with patch.object(server, "memory_manager", mm), \
             patch.object(server, "session_store", local_sessions), \
             patch.dict(os.environ, {"MEMORY_ENABLED": "enabled", "SESSION_PERSISTENCE": "disabled"}), \
             patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream("已记住")), \
             patch("agent.deepseek.DeepSeekClient.chat", fake_chat):
            spans = []
            done = None
            async for kind, data in server._chat_events("记住我只喝冰美式", None):
                if kind == "span":
                    spans.append(data["event"])
                elif kind == "done":
                    done = data
            # 立即推 done（后台抽取尚未完成或并行进行）
            self.assertIsNotNone(done)
            # 验证抽取调用参数强制 thinking=False + json_mode=True
            await mm.drain(timeout=3.0)

        self.assertEqual(len(fake_chat.calls), 1)
        self.assertFalse(fake_chat.calls[0]["thinking"])
        self.assertTrue(fake_chat.calls[0]["json_mode"])

        rows = mm.list_memories()
        self.assertEqual(len(rows), 2)
        updated = next(r for r in rows if r["id"] == old_id)
        self.assertEqual(updated["content"], "用户喝咖啡只喝冰美式")
        self.assertEqual(updated["keywords"], "冰美式")
        fts_rows = backend._conn.execute(
            "SELECT rowid FROM memories_fts WHERE memories_fts MATCH ?", ('"冰美式"',)
        ).fetchall()
        self.assertEqual(len(fts_rows), 1)

        meta = backend.get_memory_meta()
        self.assertEqual(meta["extract_calls"], 1)
        self.assertEqual(meta["extract_failures"], 0)
        self.assertEqual(meta["extract_prompt_tokens"], 100)
        self.assertEqual(meta["extract_completion_tokens"], 20)
        self.assertGreater(meta["extract_cost_cny"], 0)
        self.assertEqual(mm.stats()["extract_cost_cny"], round(meta["extract_cost_cny"], 6))

        llm_cost = sum((s.get("span") or {}).get("cost", 0) for s in spans if s["kind"] == "llm" and not s.get("active"))
        self.assertAlmostEqual(done["cost_cny"], llm_cost, places=6)
        self.assertFalse(any(s["kind"] == "memory" and "span" in s for s in spans))

        # 重复 ADD 同义内容去重
        async def run_dup():
            with patch("agent.deepseek.DeepSeekClient.chat", _chat_ok([
                {"op": "ADD", "kind": "preference", "content": "用户喝咖啡只喝冰美式", "keywords": []}
            ])):
                mm.schedule_extract(session_id="s2", turn=1, user="u", answer="a")
                await mm.drain(timeout=2.0)
        await run_dup()
        self.assertEqual(len(mm.list_memories()), 2)

    # 9. 抽取失败 / 超时 / 非法 JSON 隔离不影响对话提交
    async def test_extract_failure_timeout_and_bad_json_isolated(self):
        backend = self._backend()
        mm = MemoryManager(backend, enabled=True)
        ss = SessionStore()
        s = _settings(memory_extract_timeout=0.01)

        async def slow_chat(self, messages, tools=None, thinking=None, json_mode=False):
            await asyncio.sleep(5)

        async def err_chat(self, messages, tools=None, thinking=None, json_mode=False):
            raise DeepSeekError("网络错误模拟")

        async def bad_json_chat(self, messages, tools=None, thinking=None, json_mode=False):
            return {"answer": "抱歉，我无法抽取", "usage": {"prompt_tokens": 5, "completion_tokens": 2}}

        with patch.object(server, "session_store", ss), \
             patch.object(server, "memory_manager", mm), \
             patch.dict(os.environ, {"MEMORY_EXTRACT_TIMEOUT": "0.01"}):
            # 1) DeepSeekError
            with patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream("A1")), \
                 patch("agent.deepseek.DeepSeekClient.chat", err_chat):
                r1 = await self._collect_done(server._chat_events("Q1", None))
                await mm.drain(timeout=2.0)
            # 2) Timeout
            with patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream("A2")), \
                 patch("agent.deepseek.DeepSeekClient.chat", slow_chat):
                r2 = await self._collect_done(server._chat_events("Q2", r1["session_id"]))
                await mm.drain(timeout=2.0)
            # 3) 非法 JSON（非 JSON + ops 非数组）
            for bad in ("不是JSON", '{"ops": "not-array"}'):
                with patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream("A3")), \
                     patch("agent.deepseek.DeepSeekClient.chat", self._const_chat(bad)):
                    r3 = await self._collect_done(server._chat_events("Q3", r1["session_id"]))
            await mm.drain(timeout=2.0)

        self.assertEqual(mm.stats()["extract_failures"], 4)
        self.assertEqual(ss.get(r1["session_id"]).turns[-1].answer, "A3")
        self.assertFalse(ss._is_locked(r1["session_id"]))
        self.assertEqual(ss.get(r1["session_id"]).version, 4)

        # 后续请求恢复正常
        with patch("agent.deepseek.DeepSeekClient.chat", _chat_ok([
            {"op": "ADD", "kind": "fact", "content": "用户喜欢简洁回答", "keywords": []}
        ])):
            mm.schedule_extract(session_id="s", turn=5, user="u", answer="a", settings=s)
            await mm.drain(timeout=2.0)
        self.assertEqual(mm.stats()["count"], 1)
        self.assertFalse(mm._tasks)

    @staticmethod
    def _const_chat(text: str):
        async def fake_chat(self, messages, tools=None, thinking=None, json_mode=False):
            return {"answer": text, "usage": {"prompt_tokens": 5, "completion_tokens": 2}}
        return fake_chat

    async def _collect_done(self, gen):
        done = None
        async for kind, data in gen:
            if kind == "done":
                done = data
            self.assertNotEqual(kind, "error", data)
        self.assertIsNotNone(done)
        return done

    # 10. 置顶保护与字段清洗护栏
    async def test_protected_ops_guardrails(self):
        backend = self._backend()
        mm = MemoryManager(backend, enabled=True)
        pinned = mm.create_memory(content="人工置顶硬约束不可自动修改", kind="project", pinned=True)
        ops = [
            {"op": "UPDATE", "id": pinned["id"], "content": "模型篡改内容"},
            {"op": "DELETE", "id": pinned["id"]},
            {"op": "ADD", "kind": "invalid-kind", "content": "长" * 600, "keywords": [f"k{i}" for i in range(12)]},
            {"op": "ADD", "kind": "fact", "content": "第 4 条新记忆"},
            {"op": "ADD", "kind": "fact", "content": "第 5 条新记忆"},
            {"op": "ADD", "kind": "fact", "content": "第 6 条应被丢弃"},
            {"op": "NOOP"},
        ]
        mm._apply_ops(ops, session_id="s1", turn=1, max_items=500)
        rows = mm.list_memories()
        # 前 5 条非 NOOP：UPDATE P(忽略)、DELETE P(忽略)、ADD 超长、ADD4、ADD5 -> 共 3 条新增
        self.assertEqual(len(rows), 4)
        p_after = mm.store.get_memory(pinned["id"])
        self.assertEqual(p_after["content"], "人工置顶硬约束不可自动修改")
        long_row = next(r for r in rows if r["content"].startswith("长"))
        self.assertEqual(len(long_row["content"]), 500)
        self.assertEqual(long_row["kind"], "fact")
        self.assertEqual(len(long_row["keywords"].split()), 8)
        self.assertFalse(any("第 6 条" in r["content"] for r in rows))

        # UPDATE 不存在的 id 降级为 ADD；UPDATE 撞内容合并
        mm._apply_ops([
            {"op": "UPDATE", "id": "mem_missing", "content": "降级新增的条目"},
            {"op": "UPDATE", "id": long_row["id"], "content": "第 4 条新记忆"},
        ], session_id="s1", turn=2, max_items=500)
        rows2 = mm.list_memories()
        self.assertEqual(sum(1 for r in rows2 if r["content"] == "第 4 条新记忆"), 1)
        self.assertTrue(any(r["content"] == "降级新增的条目" for r in rows2))

    # 11. 容量 LRU 只淘汰非置顶
    async def test_capacity_lru_evicts_non_pinned_only(self):
        backend = self._backend()
        mm = MemoryManager(backend, enabled=True)
        p1 = backend.insert_memory({"content": "置顶1", "pinned": True, "created_at": 1, "updated_at": 1})
        p2 = backend.insert_memory({"content": "置顶2", "pinned": True, "created_at": 2, "updated_at": 2})
        base = time.time() - 1000
        ids = []
        for i in range(5):
            row = backend.insert_memory({"content": f"非置顶{i}", "pinned": False})
            backend._conn.execute(
                "UPDATE memories SET updated_at = ?, last_used_at = ? WHERE id = ?",
                (base + i * 10, base + i * 10, row["id"]),
            )
            ids.append(row["id"])
        # 把第 0 条的 last_used_at 提到最新，使其不被 LRU 淘汰（updated_at 仍最旧）
        backend._conn.execute(
            "UPDATE memories SET last_used_at = ? WHERE id = ?", (time.time(), ids[0])
        )
        backend._conn.commit()

        evicted = backend.enforce_memory_capacity(5)
        remaining_ids = {r["id"] for r in mm.list_memories(limit=100)}
        self.assertIn(p1["id"], remaining_ids)
        self.assertIn(p2["id"], remaining_ids)
        self.assertIn(ids[0], remaining_ids)
        self.assertIn(ids[4], remaining_ids)
        self.assertEqual(len(remaining_ids), 5)
        self.assertNotIn(ids[1], remaining_ids)
        self.assertEqual(len(evicted), 2)

    # 12. 并发后台抽取经写锁串行落库无竞争错误
    async def test_concurrent_extract_serialized_by_write_lock(self):
        backend = self._backend()
        mm = MemoryManager(backend, enabled=True)
        counter = {"n": 0}

        async def slow_chat(self, messages, tools=None, thinking=None, json_mode=False):
            await asyncio.sleep(0.01)
            counter["n"] += 1
            # 偶数任务写同一事实以检验并发去重，奇数任务写各自独立事实
            n = counter["n"]
            content = "共享并发事实" if n % 2 == 0 else f"独立事实 {n}"
            return {
                "answer": json.dumps({"ops": [{"op": "ADD", "kind": "fact", "content": content}]}, ensure_ascii=False),
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }

        with patch("agent.deepseek.DeepSeekClient.chat", slow_chat):
            for i in range(10):
                mm.schedule_extract(session_id=f"s{i}", turn=1, user=f"u{i}", answer="a")
            await asyncio.sleep(0.5)
            await mm.drain(timeout=3.0)

        meta = backend.get_memory_meta()
        self.assertEqual(meta["extract_calls"], 10)
        self.assertEqual(meta["extract_failures"], 0)
        rows = mm.list_memories()
        shared = [r for r in rows if r["content"] == "共享并发事实"]
        self.assertEqual(len(shared), 1, "并发 ADD 同内容必须去重")

    # 13. drain 在关闭连接前取消/收敛后台任务
    async def test_drain_stops_tasks_before_store_close(self):
        backend = self._backend()
        mm = MemoryManager(backend, enabled=True)
        started = asyncio.Event()

        async def forever_chat(self, messages, tools=None, thinking=None, json_mode=False):
            started.set()
            await asyncio.sleep(60)

        with patch("agent.deepseek.DeepSeekClient.chat", forever_chat):
            t1 = mm.schedule_extract(session_id="s1", turn=1, user="u", answer="a")
            t2 = mm.schedule_extract(session_id="s2", turn=1, user="u", answer="a")
            await asyncio.wait_for(started.wait(), timeout=1)
            self.assertEqual(len(mm._tasks), 2)
            await mm.drain(timeout=0.05)
            self.assertTrue(t1.done() and t2.done())
            self.assertTrue(t1.cancelled() and t2.cancelled())
        await asyncio.sleep(0.05)
        self.assertEqual(len(mm._tasks), 0)
        backend.close()
        await asyncio.sleep(0.02)  # 若任务未收敛会在此处报 closed database 异常

    async def test_subagent_context_isolated_from_memory(self):
        from agent.subagent import DELEGATE_TOOL_NAME
        from tests.test_subagent import _call, _fake_stream_factory

        backend = self._backend()
        mm = MemoryManager(backend, enabled=True)
        mm.create_memory(content="用户喝咖啡只喝冰美式", kind="preference")
        recall = mm.recall("咖啡天气一起问", settings=_settings())
        steps = [
            {"tool_calls": [_call(DELEGATE_TOOL_NAME, {"agent": "weather_analyst", "task": "北京天气"}, "d1")]},
            {"answer": "北京晴，25 度"},
            {"answer": "咖啡推荐冰美式，北京今天晴。"},
        ]
        calls: list[dict] = []
        with patch.dict(os.environ, {"DEFAULT_TONE_ID": "default"}), \
             patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream_factory(steps, calls)):
            events: dict[str, list] = {}
            async for kind, data in run_agent("咖啡天气一起问", memory_recall=recall):
                events.setdefault(kind, []).append(data)

        self.assertGreaterEqual(len(calls), 3, "主 1 + 子 1 + 主最终 1 次模型调用")
        child_messages = calls[1]["messages"]
        self.assertEqual([m["role"] for m in child_messages], ["system", "user"])
        self.assertFalse(any("【长期记忆】" in str(m.get("content")) for m in child_messages))
        child_spans = [d["event"] for d in events["span"] if d["event"].get("agentId")]
        self.assertFalse(any(e["node"] == "memory:recall" for e in child_spans))
        commit_msgs = events["commit"][0]["messages"]
        self.assertNotIn("system", [m["role"] for m in commit_msgs])
        # 工具调用闭环完整
        tc_ids = [tc["id"] for m in commit_msgs for tc in (m.get("tool_calls") or [])]
        tool_ids = [m["tool_call_id"] for m in commit_msgs if m.get("role") == "tool"]
        self.assertEqual(tc_ids, tool_ids)

    async def test_frontend_memory_recall_dom_check(self):
        import subprocess
        from agent.config import ROOT

        backend = self._backend()
        mm = MemoryManager(backend, enabled=True)
        mm.create_memory(content="用户喝咖啡只喝冰美式，不加糖", kind="preference")
        recall = mm.recall("推荐一杯咖啡", settings=_settings())
        blocks: list[str] = []
        with patch.dict(os.environ, {"DEFAULT_TONE_ID": "default"}), \
             patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream("推荐冰美式。")):
            async for kind, data in run_agent("推荐一杯咖啡", memory_recall=recall):
                blocks.append(f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n")
        with tempfile.NamedTemporaryFile("wb", suffix=".sse", delete=False) as fp:
            fp.write("".join(blocks).encode("utf-8"))
            sse_path = Path(fp.name)
        try:
            proc = subprocess.run(
                ["node", str(ROOT / "tests" / "frontend_memory_check.mjs"), str(sse_path)],
                cwd=str(ROOT), capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("frontend memory recall checks passed", proc.stdout)
        finally:
            sse_path.unlink(missing_ok=True)

    # 14. REST CRUD、FTS 触发器同步与 /api/health.memory
    def test_memory_crud_api_and_fts_triggers_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "l2_api.db"
            shared = SQLiteStore(db_file)
            s = _settings()
            ss = SessionStore(store=shared, persist_sessions=True)
            mm = MemoryManager(shared, enabled=True, settings=s)

            async def noop_start():
                return None

            async def noop_close():
                return None

            with patch.object(server, "_shared_store", shared), \
                 patch.object(server, "session_store", ss), \
                 patch.object(server, "memory_manager", mm), \
                 patch.object(server.mcp_manager, "start", noop_start), \
                 patch.object(server.mcp_manager, "close", noop_close):
                with TestClient(server.app) as client:
                    # health.memory 只暴露文件名
                    h = client.get("/api/health").json()["memory"]
                    self.assertTrue(h["enabled"])
                    self.assertEqual(h["db_path"], "l2_api.db")
                    self.assertNotIn(str(tmp), json.dumps(h))

                    # 预置一个 L1 会话行，验证记忆 CRUD 绝不触碰 sessions 表
                    now_seed = time.time()
                    shared.upsert({
                        "id": "keep-session-1",
                        "messages": [{"role": "user", "content": "保留会话"}],
                        "turns": [], "created_at": now_seed, "updated_at": now_seed, "version": 1,
                    })
                    sid = "keep-session-1"

                    created = client.post("/api/memories", json={
                        "content": "用户喜欢手冲咖啡", "kind": "preference", "pinned": True,
                    })
                    self.assertEqual(created.status_code, 200, created.text)
                    mem = created.json()
                    self.assertTrue(mem["id"].startswith("mem_"))
                    self.assertTrue(mem["pinned"])

                    got = client.get("/api/memories", params={"kind": "preference", "q": "手冲"}).json()
                    self.assertEqual(len(got["memories"]), 1)
                    self.assertEqual(got["stats"]["count"], 1)
                    self.assertEqual(got["stats"]["pinned"], 1)
                    self.assertEqual(got["stats"]["max_items"], 500)

                    patched = client.patch(f"/api/memories/{mem['id']}", json={
                        "content": "用户改用法压壶冲泡", "kind": "unknown-kind", "pinned": False,
                    }).json()
                    self.assertEqual(patched["kind"], "fact")
                    self.assertFalse(patched["pinned"])

                    # 触发器同步：旧词 FTS 查询无结果，新词可命中
                    old_fts = shared._conn.execute(
                        "SELECT rowid FROM memories_fts WHERE memories_fts MATCH ?", ('"手冲咖啡"',)
                    ).fetchall()
                    new_fts = shared._conn.execute(
                        "SELECT rowid FROM memories_fts WHERE memories_fts MATCH ?", ('"法压壶"',)
                    ).fetchall()
                    self.assertEqual(old_fts, [])
                    self.assertEqual(len(new_fts), 1)

                    # 直接 sqlite 主表写入与删除也同步 FTS（模拟 /db 管理页直接改表）
                    now = time.time()
                    with shared._conn:
                        shared._conn.execute(
                            "INSERT INTO memories (id, content, kind, pinned, created_at, updated_at, keywords, hit_count) "
                            "VALUES (?, ?, 'fact', 0, ?, ?, '', 0)",
                            ("mem_direct", "直接入库的猕猴桃偏好", now, now),
                        )
                    direct_fts = shared._conn.execute(
                        "SELECT rowid FROM memories_fts WHERE memories_fts MATCH ?", ('"猕猴桃"',)
                    ).fetchall()
                    self.assertEqual(len(direct_fts), 1)
                    self.assertEqual(len(mm.recall("猕猴桃怎么挑")["items"]), 1)

                    self.assertEqual(client.delete(f"/api/memories/{mem['id']}").status_code, 200)
                    self.assertEqual(client.delete(f"/api/memories/{mem['id']}").status_code, 200)
                    self.assertEqual(client.delete("/api/memories/mem_direct").status_code, 200)
                    after_fts = shared._conn.execute(
                        "SELECT rowid FROM memories_fts WHERE memories_fts MATCH ?", ('"猕猴桃"',)
                    ).fetchall()
                    self.assertEqual(after_fts, [])
                    self.assertEqual(client.get("/api/memories").json()["stats"]["count"], 0)

                    # sessions 表完全未受影响
                    self.assertEqual(shared.count(), 1)
                    self.assertEqual(shared.load_all()[0]["id"], sid)
                    self.assertEqual(client.patch("/api/memories/not_exist", json={"pinned": True}).status_code, 404)
                self.assertFalse(shared.opened)

            # memory_manager 为 None 时返回 503
            with patch.object(server, "memory_manager", None):
                self.assertEqual(client_status_503(), 503)


def client_status_503() -> int:
    # 不进入 lifespan，仅验证路由层的依赖检查
    client = TestClient(server.app)
    return client.get("/api/memories").status_code


class FactMemoryConfigAndClientTests(unittest.TestCase):
    def test_settings_clamps_and_flags(self):
        with patch.dict(os.environ, {
            "MEMORY_ENABLED": "enabled", "MEMORY_TOP_K": "99", "MEMORY_MAX_CHARS": "10",
            "MEMORY_MAX_ITEMS": "2", "MEMORY_EXTRACT_TIMEOUT": "12.5",
        }):
            s = get_settings()
            self.assertTrue(s.memory_enabled)
            self.assertEqual(s.memory_top_k, 20)
            self.assertEqual(s.memory_max_chars, 200)
            self.assertEqual(s.memory_max_items, 20)
            self.assertEqual(s.memory_extract_timeout, 12.5)

    def test_deepseek_payload_and_chat_params_backward_compatible(self):
        s = replace(get_settings(), thinking=True, reasoning_effort="high")
        client = DeepSeekClient(s)
        default_body = client.payload("hi", stream=False)
        self.assertEqual(default_body["thinking"], {"type": "enabled"})
        self.assertEqual(default_body["reasoning_effort"], "high")
        self.assertNotIn("response_format", default_body)

        extract_body = client.payload("hi", stream=False, thinking=False, json_mode=True)
        self.assertEqual(extract_body["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", extract_body)
        self.assertEqual(extract_body["response_format"], {"type": "json_object"})

        html = (Path(__file__).resolve().parent.parent / "index.html").read_text(encoding="utf-8")
        self.assertIn("'memory:recall': '记忆召回'", html)


if __name__ == "__main__":
    unittest.main()
