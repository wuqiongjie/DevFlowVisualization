"""会话存储层单元测试：事务、按轮裁剪、单轮工具截断、并发锁与回收。"""
from __future__ import annotations

import asyncio
import copy
import json
import unittest
from dataclasses import replace

from agent.config import get_settings
from agent.session import SessionStore


def _settings(**overrides) -> object:
    # 本文件聚焦裁剪算法本身，默认开启裁剪；集成测试另行验证开关行为
    return replace(get_settings(), session_trim_enabled=True, **overrides)


def _turn_messages(ask: str, answer: str, *, tool_text: str = "晴", call_id: str = "call_1") -> list[dict]:
    result = {"ok": True, "result": tool_text, "city": "北京"}
    return [
        {"role": "user", "content": ask},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": call_id,
                "type": "function",
                "function": {"name": "get_weather", "arguments": '{"city": "北京"}'},
            }],
        },
        {"role": "tool", "tool_call_id": call_id, "content": json.dumps(result, ensure_ascii=False)},
        {"role": "assistant", "content": answer},
    ]


def _assert_turn_ranges(tc, store, sid: str, expected_pairs: list[tuple[str, str]]) -> None:
    """校验每条 TurnRecord 的 [start, end) 与 messages 完全对齐且轮号单调递增。"""
    sess = store.get(sid)
    turns = sess.turns
    tc.assertEqual(len(turns), len(expected_pairs))
    tc.assertEqual(turns[0].start, 0)
    for prev, cur in zip(turns, turns[1:]):
        tc.assertEqual(cur.start, prev.end)
        tc.assertEqual(cur.turn, prev.turn + 1)
    tc.assertEqual(turns[-1].end, len(sess.messages))
    for record, (ask, ans) in zip(turns, expected_pairs):
        chunk = sess.messages[record.start : record.end]
        tc.assertEqual(chunk[0], {"role": "user", "content": ask})
        tc.assertEqual(chunk[-1], {"role": "assistant", "content": ans})


class SessionStoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_prepare_rollback_does_not_pollute_history(self):
        store = SessionStore()
        s = _settings()
        p = await store.prepare(None, "问题 1", s)
        self.assertEqual(p.turn, 1)
        self.assertEqual(p.history, [])
        self.assertEqual(store.get(p.session.id).messages, [])
        store.rollback(p.session.id)
        self.assertEqual(store.active_count, 1)

        p2 = await store.prepare(p.session.id, "问题 1 重试", s)
        self.assertEqual(p2.turn, 1)
        self.assertEqual(p2.history, [])
        store.rollback(p2.session.id)

    async def test_commit_accumulates_turns_and_tool_pairs(self):
        store = SessionStore()
        s = _settings()
        p1 = await store.prepare(None, "北京天气", s)
        msgs1 = _turn_messages("北京天气", "晴，25 度")
        await store.commit(p1.session.id, msgs1, user="北京天气", answer="晴，25 度", tools=["get_weather"])

        p2 = await store.prepare(p1.session.id, "那明天呢", s)
        self.assertEqual(p2.turn, 2)
        self.assertEqual(len(p2.history), 4)
        self.assertEqual(p2.history[0]["content"], "北京天气")
        # 提供的历史是快照，修改它不影响会话存储
        p2.history[0]["content"] = "被篡改"
        self.assertEqual(store.get(p1.session.id).messages[0]["content"], "北京天气")

        msgs2 = msgs1 + _turn_messages("那明天呢", "多云", call_id="call_2")
        await store.commit(p1.session.id, msgs2, user="那明天呢", answer="多云")
        sess = store.get(p1.session.id)
        self.assertEqual(len(sess.turns), 2)
        self.assertEqual(sess.turns[0].start, 0)
        self.assertEqual(sess.turns[0].end, 4)
        self.assertEqual(sess.turns[1].start, 4)
        self.assertEqual(sess.turns[1].end, 8)
        self.assertEqual(sess.version, 2)

    async def test_trim_by_turns_keeps_tool_pairs_intact(self):
        store = SessionStore()
        s = _settings(max_history_turns=2, max_history_chars=48000)
        p = await store.prepare(None, "Q1", s)
        messages = []
        for i in range(1, 5):
            messages.extend(_turn_messages(f"Q{i}", f"A{i}", call_id=f"call_{i}"))
            await store.commit(p.session.id, messages, user=f"Q{i}", answer=f"A{i}")

        p2 = await store.prepare(p.session.id, "Q5", s)
        self.assertEqual(p2.evicted_turns, 2)
        self.assertEqual(len(p2.history), 8)
        self.assertEqual([m["content"] for m in p2.history if m["role"] == "user"], ["Q3", "Q4"])
        ids = [tc["id"] for m in p2.history if m["role"] == "assistant" for tc in (m.get("tool_calls") or [])]
        tool_ids = [m["tool_call_id"] for m in p2.history if m["role"] == "tool"]
        self.assertEqual(ids, tool_ids)
        store.rollback(p2.session.id)

    async def test_trim_by_chars_drops_oldest_turns(self):
        store = SessionStore()
        s = _settings(max_history_turns=10, max_history_chars=600)
        p = await store.prepare(None, "Q1", s)
        messages = []
        for i in range(1, 5):
            messages.extend(_turn_messages(f"Q{i}", f"A{i}" + "长" * 300, call_id=f"call_{i}"))
            await store.commit(p.session.id, messages, user=f"Q{i}", answer=f"A{i}")

        p2 = await store.prepare(p.session.id, "Q5", s)
        self.assertGreater(p2.evicted_turns, 0)
        self.assertLessEqual(sum(len(m["content"] or "") for m in p2.history), 600)
        users = [m["content"] for m in p2.history if m["role"] == "user"]
        self.assertEqual(users, ["Q4"])
        store.rollback(p2.session.id)

    async def test_single_oversized_turn_shrinks_tool_json(self):
        store = SessionStore()
        s = _settings(max_history_turns=10, max_history_chars=1200)
        p = await store.prepare(None, "读取大文件", s)
        big_text = "长文本数据" * 1000
        messages = _turn_messages("读取大文件", "已读取", tool_text=big_text)
        await store.commit(p.session.id, messages, user="读取大文件", answer="已读取", tools=["fs_read_text_file"])

        p2 = await store.prepare(p.session.id, "继续", s)
        self.assertEqual(p2.evicted_turns, 0)
        self.assertEqual(p2.truncated_tools, 1)
        tool_msg = next(m for m in p2.history if m["role"] == "tool")
        self.assertEqual(tool_msg["tool_call_id"], "call_1")
        parsed = json.loads(tool_msg["content"])
        self.assertTrue(parsed["ok"])
        self.assertLess(len(tool_msg["content"]), 1200)
        self.assertIn("截断", parsed["result"])
        store.rollback(p2.session.id)

    async def test_commit_rebases_turn_ranges_after_turn_trim(self):
        store = SessionStore()
        s = _settings(max_history_turns=2, max_history_chars=48000)
        p = await store.prepare(None, "Q1", s)
        sid = p.session.id
        pairs = []
        for i in range(1, 8):
            prepared = p if i == 1 else await store.prepare(sid, f"Q{i}", s)
            ask, ans = f"Q{i}", f"A{i}"
            msgs = list(prepared.history) + [
                {"role": "user", "content": ask},
                {"role": "assistant", "content": ans},
            ]
            await store.commit(
                sid, msgs, user=ask, answer=ans,
                trim_start=prepared.trim_start, kept_turns=prepared.kept_turns,
            )
            pairs.append((ask, ans))
            # 裁剪保留最近 MAX_HISTORY_TURNS 轮历史 + 当前轮
            expected = pairs[-(s.max_history_turns + 1) :]
            _assert_turn_ranges(self, store, sid, expected)

        next_p = await store.prepare(sid, "Q8", s)
        self.assertEqual([m["content"] for m in next_p.history], ["Q6", "A6", "Q7", "A7"])
        self.assertEqual(next_p.turn, 8)
        store.rollback(sid)

    async def test_commit_rebases_turn_ranges_after_char_trim(self):
        store = SessionStore()
        s = _settings(max_history_turns=10, max_history_chars=600)
        p = await store.prepare(None, "Q1", s)
        sid = p.session.id
        pairs = []
        for i in range(1, 6):
            prepared = p if i == 1 else await store.prepare(sid, f"Q{i}", s)
            ask, ans = f"Q{i}", f"A{i}" + "长" * 300
            msgs = list(prepared.history) + [
                {"role": "user", "content": ask},
                {"role": "assistant", "content": ans},
            ]
            await store.commit(
                sid, msgs, user=ask, answer=ans,
                trim_start=prepared.trim_start, kept_turns=prepared.kept_turns,
            )
            pairs.append((ask, ans))
            sess = store.get(sid)
            self.assertLessEqual(len(sess.turns), len(pairs))
            _assert_turn_ranges(self, store, sid, pairs[-len(sess.turns) :])
        self.assertEqual(store.get(sid).turns[-1].user, "Q5")
        store.rollback(sid)

    async def test_concurrent_same_session_serialized(self):
        store = SessionStore()
        s = _settings()
        p1 = await store.prepare(None, "Q1", s)
        order: list[str] = []
        history_len: list[int] = []

        async def worker(prepared, label):
            order.append(f"{label}:start")
            await asyncio.sleep(0.01)
            msgs = copy.deepcopy(prepared.history) + [
                {"role": "user", "content": label},
                {"role": "assistant", "content": label},
            ]
            await store.commit(prepared.session.id, msgs, user=label, answer=label)
            order.append(f"{label}:end")

        async def second():
            p2 = await store.prepare(p1.session.id, "Q2", s)
            history_len.append(len(p2.history))
            await worker(p2, "B")

        await asyncio.gather(worker(p1, "A"), second())
        self.assertEqual(order, ["A:start", "A:end", "B:start", "B:end"])
        self.assertEqual(history_len, [2])

    async def test_reset_and_unknown_session_id(self):
        store = SessionStore()
        s = _settings()
        p = await store.prepare(None, "Q1", s)
        await store.commit(p.session.id, [{"role": "user", "content": "Q1"}, {"role": "assistant", "content": "A1"}],
                           user="Q1", answer="A1")
        await store.reset(p.session.id)
        await store.reset(p.session.id)  # 幂等
        self.assertIsNone(store.get(p.session.id))

        p2 = await store.prepare(p.session.id, "Q1", s)
        self.assertNotEqual(p2.session.id, p.session.id)
        self.assertEqual(p2.history, [])
        store.rollback(p2.session.id)

    async def test_ttl_and_max_sessions_sweep(self):
        store = SessionStore()
        s = _settings(session_ttl_minutes=1, max_sessions=2)
        p1 = await store.prepare(None, "Q1", s)
        store.rollback(p1.session.id)
        p2 = await store.prepare(None, "Q2", s)
        store.rollback(p2.session.id)
        p3 = await store.prepare(None, "Q3", s)
        store.rollback(p3.session.id)
        self.assertEqual(store.active_count, 3)
        self.assertEqual(store.sweep(s), 1)
        self.assertEqual(store.active_count, 2)
        self.assertIsNone(store.get(p1.session.id))

        store.get(p2.session.id).updated_at -= 120
        self.assertEqual(store.sweep(s), 1)
        self.assertIsNone(store.get(p2.session.id))

    async def test_transaction_rollback_on_exception_and_missing_commit(self):
        store = SessionStore()
        s = _settings()
        with self.assertRaises(RuntimeError):
            async with store.transaction(None, "Q1", s) as prepared:
                sid = prepared.session.id
                raise RuntimeError("boom")
        self.assertEqual(store.get(sid).messages, [])

        async with store.transaction(sid, "Q1", s):
            pass  # 未调用 commit，退出时自动回滚
        self.assertEqual(store.get(sid).messages, [])
        self.assertFalse(store._is_locked(sid))


if __name__ == "__main__":
    unittest.main()
