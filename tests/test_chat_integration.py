"""多轮对话存取链路集成测试（不调用真实 DeepSeek / MCP）。"""
from __future__ import annotations

import asyncio
import json
import os
import unittest
from dataclasses import replace
from unittest.mock import patch

from agent import server
from agent.config import Settings, get_settings
from agent.deepseek import DeepSeekError
from agent.runner import run_agent
from agent.trace import make_event


def _settings(**overrides) -> Settings:
    return replace(get_settings(), **overrides)


def _fake_stream(answer: str, tool_calls: list[dict] | None = None):
    async def stream(_self, messages, tools=None):
        yield {"type": "delta", "content": answer}
        if tool_calls:
            yield {"type": "tool_calls", "calls": tool_calls, "usage": {"prompt_tokens": 10, "completion_tokens": 5}, "model": "fake"}
        else:
            yield {"type": "usage", "usage": {"prompt_tokens": 10, "completion_tokens": 5}, "model": "fake"}

    return stream


class RunnerMultiTurnTests(unittest.IsolatedAsyncioTestCase):
    async def test_history_in_payload_and_commit_closes_assistant(self):
        history = [
            {"role": "user", "content": "上一轮问题"},
            {"role": "assistant", "content": "上一轮回答"},
        ]
        meta = {
            "history_turns": 1, "history_chars": 20, "trim_enabled": False,
            "evicted_turns": 0, "truncated_tools": 0,
            "preview_evicted_turns": 0, "preview_truncated_tools": 0, "preview_chars": 20,
        }
        events = {}
        with patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream("本轮回答")):
            async for kind, data in run_agent("本轮问题", history=history, turn=2, context_meta=meta):
                events.setdefault(kind, []).append(data)

        spans = {d["seq"]: d["event"] for d in events["span"]}
        context = next(e for e in spans.values() if e["node"] == "context" and e["loop"] == 1)
        self.assertIn("2 条历史 + 1 条 user 消息", context["title"])
        self.assertIn("裁剪未启用", context["payload"]["output"])
        self.assertIn("裁剪预览", context["payload"]["output"])
        llm = next(e for e in spans.values() if e["node"] == "llm" and not e.get("active"))
        self.assertEqual(len(llm["payload"]["input"]["messages"]), 3)
        self.assertEqual(llm["payload"]["input"]["messages"][0]["content"], "上一轮问题")
        commit = events["commit"][0]
        self.assertEqual(commit["messages"][-1], {"role": "assistant", "content": "本轮回答"})
        self.assertEqual(events["done"][0]["turn"], 2)
        self.assertTrue(all(e["phase"] is not None for e in events["phase"]))
        self.assertTrue(all(e.get("turn") == 2 for e in events["phase"]))

    async def test_commit_closes_tool_call_chain(self):
        calls = [{
            "id": "call_1", "name": "get_weather", "arguments": {"city": "北京"},
        }]
        counter = {"n": 0}

        async def fake_stream(_self, messages, tools=None):
            counter["n"] += 1
            yield {"type": "delta", "content": "今天晴" if counter["n"] > 1 else ""}
            if counter["n"] == 1:
                yield {"type": "tool_calls", "calls": calls,
                       "usage": {"prompt_tokens": 10, "completion_tokens": 5}, "model": "fake"}
            else:
                yield {"type": "usage", "usage": {"prompt_tokens": 10, "completion_tokens": 5}, "model": "fake"}

        async def fake_tool(_name, _args, _settings):
            return {"ok": True, "result": "晴"}

        events = {}
        with patch("agent.runner.DeepSeekClient.stream_chat", fake_stream), \
             patch("agent.runner.call_tool", fake_tool):
            async for kind, data in run_agent("北京天气"):
                events.setdefault(kind, []).append(data)

        msgs = events["commit"][0]["messages"]
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "tool", "assistant"])
        self.assertEqual(msgs[1]["tool_calls"][0]["id"], msgs[2]["tool_call_id"])
        self.assertEqual(msgs[-1]["content"], "今天晴")

    async def test_deepseek_error_skips_commit_without_keyerror(self):
        async def fake_stream(_self, messages, tools=None):
            raise DeepSeekError("上游模型超时")
            if False:
                yield {}

        events = {}
        with patch("agent.runner.DeepSeekClient.stream_chat", fake_stream):
            async for kind, data in run_agent("本轮问题"):
                events.setdefault(kind, []).append(data)

        self.assertEqual(len(events["error"]), 1)
        self.assertEqual(events["error"][0]["message"], "上游模型超时")
        self.assertNotIn("commit", events)
        self.assertNotIn("done", events)
        spans = {d["seq"]: d["event"] for d in events["span"]}
        self.assertTrue(any(e["node"] == "llm" and e.get("error") for e in spans.values()))

    async def test_tool_round_limit_skips_commit(self):
        async def fake_stream(_self, messages, tools=None):
            yield {"type": "tool_calls", "calls": [{
                "id": "call_1", "name": "get_weather", "arguments": {"city": "北京"},
            }], "usage": {"prompt_tokens": 10, "completion_tokens": 5}, "model": "fake"}

        async def fake_tool(_name, _args, _settings):
            return {"ok": True, "result": "晴"}

        events = {}
        with patch("agent.runner.MAX_TOOL_ROUNDS", 2), \
             patch("agent.runner.DeepSeekClient.stream_chat", fake_stream), \
             patch("agent.runner.call_tool", fake_tool):
            async for kind, data in run_agent("北京天气"):
                events.setdefault(kind, []).append(data)

        self.assertIn("已达到最多 2 轮工具调用上限", events["error"][0]["message"])
        self.assertNotIn("commit", events)
        self.assertNotIn("done", events)


def _fake_runner(message, mcp=None, *, history=None, turn=1, context_meta=None, tone_id=None):
    meta = context_meta or {}

    async def generator():
        merged = list(history or []) + [
            {"role": "user", "content": message},
            {"role": "assistant", "content": f"回答{turn}"},
        ]
        yield ("span", {"seq": 1, "event": make_event(
            1, node="context", kind="context", loop=1, off=1, dur=1,
            title=f"组装上下文 · {len(history or [])} 条历史 + 1 条 user 消息",
            desc="测试上下文",
            payload={"input": {"messages": merged}, "output": (
                "裁剪已启用" if meta.get("trim_enabled") else "裁剪未启用"
            ) + f" · 淘汰 {meta.get('evicted_turns', 0)} 轮"},
        )})
        yield ("commit", {
            "messages": merged, "answer": f"回答{turn}",
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            "cost_cny": 0.001, "loops": 1, "tools": [],
        })
        yield ("done", {
            "answer": f"回答{turn}", "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            "cost_cny": 0.001, "model": "fake", "loops": 1, "tools": [], "turn": turn,
        })

    return generator()


class ServerSessionIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        server.session_store.clear()

    def tearDown(self):
        server.session_store.clear()

    async def test_two_turns_store_and_read_without_trim(self):
        with patch.dict(os.environ, {"SESSION_TRIM_ENABLED": "disabled"}), \
             patch("agent.server.run_agent", _fake_runner):
            r1 = await server.chat(server.ChatRequest(message="Q1"))
            sid = r1["session_id"]
            self.assertEqual(r1["turn"], 1)
            self.assertTrue(sid)
            self.assertEqual(len(server.session_store.get(sid).messages), 2)

            with patch("agent.server.run_agent", side_effect=lambda *a, **kw: _fake_runner(*a, **kw)) as mock:
                r2 = await server.chat(server.ChatRequest(message="Q2", session_id=sid))
                passed = mock.call_args.kwargs
                self.assertEqual(passed["history"], [
                    {"role": "user", "content": "Q1"},
                    {"role": "assistant", "content": "回答1"},
                ])
                self.assertEqual(passed["turn"], 2)
                self.assertEqual(r2["session_id"], sid)
                self.assertEqual(r2["turn"], 2)
                self.assertEqual(len(server.session_store.get(sid).messages), 4)

            spans = {e["seq"]: e for e in r2["events"]}
            context = next(e for e in spans.values() if e["node"] == "context" and e["loop"] == 1)
            self.assertIn("2 条历史 + 1 条 user 消息", context["title"])
            self.assertIn("裁剪未启用", context["payload"]["output"])

    async def test_trim_toggle_changes_read_history(self):
        with patch.dict(os.environ, {
            "SESSION_TRIM_ENABLED": "disabled",
            "MAX_HISTORY_TURNS": "1",
        }), patch("agent.server.run_agent", _fake_runner):
            r1 = await server.chat(server.ChatRequest(message="Q1"))
            sid = r1["session_id"]
            await server.chat(server.ChatRequest(message="Q2", session_id=sid))
            self.assertEqual(len(server.session_store.get(sid).turns), 2)

            with patch("agent.server.run_agent", wraps=_fake_runner) as spy:
                await server.chat(server.ChatRequest(message="Q3", session_id=sid))
                history = spy.call_args.kwargs["history"]
                self.assertEqual(len(history), 4)  # 关闭裁剪：保留全部 2 轮

        with patch.dict(os.environ, {
            "SESSION_TRIM_ENABLED": "enabled",
            "MAX_HISTORY_TURNS": "1",
        }), patch("agent.server.run_agent", _fake_runner):
            with patch("agent.server.run_agent", wraps=_fake_runner) as spy:
                r4 = await server.chat(server.ChatRequest(message="Q4", session_id=sid))
                history = spy.call_args.kwargs["history"]
                self.assertEqual(len(history), 2)  # 开启裁剪：仅保留最新 1 轮
                context = next(e for e in r4["events"] if e["node"] == "context" and e["loop"] == 1)
                self.assertIn("裁剪已启用", context["payload"]["output"])
                self.assertIn("淘汰 2 轮", context["payload"]["output"])

    async def test_trim_enabled_keeps_turn_ranges_aligned(self):
        with patch.dict(os.environ, {
            "SESSION_TRIM_ENABLED": "enabled",
            "MAX_HISTORY_TURNS": "2",
            "MAX_HISTORY_CHARS": "48000",
        }), patch("agent.server.run_agent", _fake_runner):
            sid = None
            for i in range(1, 6):
                r = await server.chat(server.ChatRequest(message=f"Q{i}", session_id=sid))
                sid = r["session_id"]
                sess = server.session_store.get(sid)
                self.assertEqual(sess.turns[0].start, 0)
                self.assertEqual(sess.turns[-1].end, len(sess.messages))
                for prev, cur in zip(sess.turns, sess.turns[1:]):
                    self.assertEqual(cur.start, prev.end)
                    self.assertEqual(cur.turn, prev.turn + 1)
                for record in sess.turns:
                    chunk = sess.messages[record.start : record.end]
                    self.assertEqual(chunk[0]["content"], record.user)
                    self.assertEqual(chunk[-1]["content"], record.answer)
            self.assertEqual(len(server.session_store.get(sid).turns), 3)
            self.assertEqual(
                [m["content"] for m in server.session_store.get(sid).messages],
                ["Q3", "回答3", "Q4", "回答4", "Q5", "回答5"],
            )

    async def test_sse_stream_hides_commit_and_emits_session_id(self):
        with patch.dict(os.environ, {"SESSION_TRIM_ENABLED": "disabled"}), \
             patch("agent.server.run_agent", _fake_runner):
            resp = await server.chat_stream(server.ChatRequest(message="Q1"))
            body = ""
            async for chunk in resp.body_iterator:
                body += chunk
        text = body
        self.assertNotIn("event: commit", text)
        self.assertIn("event: done", text)
        self.assertIn('"turn": 1', text)
        self.assertIn('"session_id":', text)

    async def test_stream_abort_rolls_back_and_releases_lock(self):
        async def hanging_runner(message, mcp=None, **kwargs):
            yield ("span", {"seq": 1, "event": make_event(
                1, node="user", kind="user", title="t", desc="d", off=1, dur=1,
            )})
            await asyncio.Event().wait()

        with patch.dict(os.environ, {"SESSION_TRIM_ENABLED": "disabled"}), \
             patch("agent.server.run_agent", hanging_runner):
            resp = await server.chat_stream(server.ChatRequest(message="Q1"))
            agen = resp.body_iterator
            await agen.__anext__()
            sid = next(iter(server.session_store._sessions))
            self.assertTrue(server.session_store._is_locked(sid))
            await agen.aclose()
            self.assertFalse(server.session_store._is_locked(sid))
            self.assertEqual(server.session_store.get(sid).messages, [])

    async def test_reset_clears_session(self):
        with patch.dict(os.environ, {"SESSION_TRIM_ENABLED": "disabled"}), \
             patch("agent.server.run_agent", _fake_runner):
            r1 = await server.chat(server.ChatRequest(message="Q1"))
            sid = r1["session_id"]
            res = await server.reset_session(server.ResetRequest(session_id=sid))
            self.assertTrue(res["ok"])
            self.assertIsNone(server.session_store.get(sid))

            with patch("agent.server.run_agent", wraps=_fake_runner) as spy:
                r2 = await server.chat(server.ChatRequest(message="Q2", session_id=sid))
                self.assertNotEqual(r2["session_id"], sid)
                self.assertEqual(spy.call_args.kwargs["history"], [])
                self.assertEqual(r2["turn"], 1)


if __name__ == "__main__":
    unittest.main()
