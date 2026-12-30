"""会话列表与详情接口单元测试：标题派生、摘要排序、详情重建、忙碌标记与回收。"""
from __future__ import annotations

import subprocess
import unittest
from dataclasses import replace
from pathlib import Path

from fastapi import HTTPException

from agent import server
from agent.config import ROOT, get_settings
from agent.session import Session, SessionStore, TurnRecord, title_of


def _settings(**overrides) -> object:
    return replace(get_settings(), **overrides)


async def _add_turn(store: SessionStore, sid: str | None, ask: str, answer: str, cost: float = 0.01):
    s = _settings()
    prepared = await store.prepare(sid, ask, s)
    sid = prepared.session.id
    messages = [
        {"role": "user", "content": ask},
        {"role": "assistant", "content": answer},
    ]
    await store.commit(
        sid,
        messages,
        user=ask,
        answer=answer,
        usage={"prompt_tokens": 100, "completion_tokens": 50},
        cost_cny=cost,
        loops=2,
        tools=["get_weather", "fs_read_text_file"],
    )
    return sid


class SessionListTests(unittest.IsolatedAsyncioTestCase):
    def test_title_of_from_first_turn(self):
        empty = Session(id="empty")
        self.assertEqual(title_of(empty), "空会话")

        sess = Session(
            id="s1",
            turns=[TurnRecord(turn=1, user="  北京  天气\n如何？  ", answer="晴")],
        )
        self.assertEqual(title_of(sess), "北京 天气 如何？")

        sess.turns[0].user = "长" * 40
        self.assertEqual(title_of(sess), "长" * 32 + "…")

    async def test_summaries_sorted_limited_and_without_messages(self):
        store = SessionStore()
        sid1 = await _add_turn(store, None, "会话一", "回答一", cost=0.0123)
        sid2 = await _add_turn(store, None, "会话二", "回答二", cost=0.0456)
        # 人为拉开更新时间，确保排序可判定
        store.get(sid1).updated_at -= 10
        store.get(sid2).updated_at += 10
        await _add_turn(store, sid2, "会话二追问", "回答二追问", cost=0.001)

        items = store.list_summaries(limit=10)
        self.assertEqual([i["id"] for i in items], [sid2, sid1])
        self.assertEqual(items[0]["title"], "会话二")
        self.assertEqual(items[0]["turns"], 2)
        self.assertAlmostEqual(items[0]["cost_cny"], 0.0466, places=4)
        self.assertEqual(items[0]["tokens_in"], 200)
        self.assertEqual(items[0]["tokens_out"], 100)
        self.assertNotIn("messages", items[0])
        self.assertEqual([i["id"] for i in store.list_summaries(limit=1)], [sid2])

    async def test_detail_returns_display_turns(self):
        store = SessionStore()
        sid = await _add_turn(store, None, "北京天气", "晴，25 度")
        detail = store.get_detail(sid)
        self.assertEqual(detail["id"], sid)
        self.assertEqual(detail["title"], "北京天气")
        self.assertEqual(len(detail["turns"]), 1)
        turn = detail["turns"][0]
        self.assertEqual(turn["user"], "北京天气")
        self.assertEqual(turn["answer"], "晴，25 度")
        self.assertEqual(turn["tools"], ["get_weather", "fs_read_text_file"])
        self.assertEqual(turn["usage"]["prompt_tokens"], 100)
        self.assertNotIn("start", turn)
        self.assertNotIn("end", turn)
        self.assertIsNone(store.get_detail("missing"))

    async def test_busy_flag_and_sweep_reflected_in_list(self):
        store = SessionStore()
        s = _settings()
        prepared = await store.prepare(None, "正在执行", s)
        sid = prepared.session.id
        self.assertTrue(store.list_summaries()[0]["busy"])
        store.rollback(sid)
        self.assertFalse(store.list_summaries()[0]["busy"])

        # 空闲超时回收后，列表同步收敛
        store.get(sid).updated_at -= 3600
        self.assertEqual(store.sweep(replace(s, session_ttl_minutes=30)), 1)
        self.assertEqual(store.list_summaries(s), [])

    async def test_http_routes(self):
        store = SessionStore()
        sid = await _add_turn(store, None, "列出文件", "README.md")
        old_store = server.session_store
        server.session_store = store
        try:
            data = await server.list_sessions(limit=50)
            self.assertEqual(data["active"], 1)
            self.assertEqual(data["sessions"][0]["id"], sid)
            self.assertEqual(data["sessions"][0]["title"], "列出文件")

            detail = await server.get_session(sid)
            self.assertEqual(detail["turns"][0]["answer"], "README.md")

            with self.assertRaises(HTTPException) as cm:
                await server.get_session("not-exist")
            self.assertEqual(cm.exception.status_code, 404)
        finally:
            server.session_store = old_store


class FrontendSessionListTests(unittest.TestCase):
    def test_list_render_switch_and_delete(self):
        proc = subprocess.run(
            ["node", str(Path(__file__).parent / "frontend_session_list_check.mjs")],
            cwd=str(ROOT), capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("frontend session list checks passed", proc.stdout)


if __name__ == "__main__":
    unittest.main()
