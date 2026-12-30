"""角色语气预设（配置层）回归测试：不调用真实 DeepSeek / MCP。"""
from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from agent import server
from agent.config import get_settings
from agent.presets import (
    DEFAULT_TONE_ID,
    TONE_PRESETS,
    resolve_tone,
    resolved_tone_id,
    tone_catalog,
)
from agent.runner import run_agent


def _stream_factory(answer: str = "测试回答", capture: list | None = None):
    async def fake_stream(_self, messages, tools=None):
        if capture is not None:
            capture.append([dict(m) for m in messages])
        yield {"type": "delta", "content": answer}
        yield {"type": "usage", "usage": {"prompt_tokens": 10, "completion_tokens": 5}, "model": "fake"}

    return fake_stream


def _tool_stream_factory(capture: list | None = None):
    calls = [{"id": "call_1", "name": "get_weather", "arguments": {"city": "北京"}}]
    counter = {"n": 0}

    async def fake_stream(_self, messages, tools=None):
        counter["n"] += 1
        if capture is not None:
            capture.append([dict(m) for m in messages])
        yield {"type": "delta", "content": "晴" if counter["n"] > 1 else ""}
        if counter["n"] == 1:
            yield {"type": "tool_calls", "calls": calls,
                   "usage": {"prompt_tokens": 10, "completion_tokens": 5}, "model": "fake"}
        else:
            yield {"type": "usage", "usage": {"prompt_tokens": 10, "completion_tokens": 5}, "model": "fake"}

    async def fake_tool(_name, _args, _settings):
        return {"ok": True, "result": "晴"}

    return fake_stream, fake_tool


class PresetUnitTests(unittest.TestCase):
    def test_catalog_and_boundary_statement(self):
        catalog = tone_catalog()
        self.assertEqual(len(catalog), 6)
        self.assertEqual(catalog[0]["id"], DEFAULT_TONE_ID)
        for item in catalog:
            self.assertEqual(set(item), {"id", "label", "desc"})
        self.assertEqual(TONE_PRESETS[DEFAULT_TONE_ID].system, "")
        for key, preset in TONE_PRESETS.items():
            if key == DEFAULT_TONE_ID:
                continue
            self.assertIn("只调整语言表达风格", preset.system)
            self.assertTrue(preset.label and preset.desc)

    def test_resolve_tone_fallback(self):
        with patch.dict(os.environ, {"DEFAULT_TONE_ID": "default"}):
            self.assertIsNone(resolve_tone(None))
            self.assertIsNone(resolve_tone(""))
            self.assertIsNone(resolve_tone("default"))
            self.assertIsNone(resolve_tone("unknown-tone"))
            self.assertEqual(resolve_tone("concise").id, "concise")
            self.assertEqual(resolved_tone_id("unknown-tone"), "default")
            self.assertEqual(resolved_tone_id("formal"), "formal")

    def test_config_default_tone_id_fallback(self):
        with patch.dict(os.environ, {"DEFAULT_TONE_ID": "skeptical"}):
            self.assertEqual(get_settings().default_tone_id, "skeptical")
        with patch.dict(os.environ, {"DEFAULT_TONE_ID": "not-exist"}):
            self.assertEqual(get_settings().default_tone_id, "default")


class RunnerToneTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_does_not_inject_system(self):
        capture: list = []
        events: dict = {}
        with patch.dict(os.environ, {"DEFAULT_TONE_ID": "default"}), \
             patch("agent.runner.DeepSeekClient.stream_chat", _stream_factory("标准回答", capture)):
            async for kind, data in run_agent("本轮问题"):
                events.setdefault(kind, []).append(data)

        self.assertEqual(capture[0][0]["role"], "user")
        spans = {d["seq"]: d["event"] for d in events["span"]}
        context = next(e for e in spans.values() if e["node"] == "context" and e["loop"] == 1)
        self.assertNotIn("system 语气", context["title"])
        self.assertNotIn("语气预设", context["payload"]["output"])
        self.assertEqual([m["role"] for m in events["commit"][0]["messages"]], ["user", "assistant"])
        self.assertEqual(events["done"][0]["tone_id"], "default")

    async def test_concise_injects_system_and_commit_strips(self):
        capture: list = []
        events: dict = {}
        with patch.dict(os.environ, {"DEFAULT_TONE_ID": "default"}), \
             patch("agent.runner.DeepSeekClient.stream_chat", _stream_factory("简短回答", capture)):
            async for kind, data in run_agent("本轮问题", tone_id="concise"):
                events.setdefault(kind, []).append(data)

        self.assertEqual(capture[0][0], {"role": "system", "content": TONE_PRESETS["concise"].system})
        self.assertEqual(capture[0][1], {"role": "user", "content": "本轮问题"})
        spans = {d["seq"]: d["event"] for d in events["span"]}
        context = next(e for e in spans.values() if e["node"] == "context" and e["loop"] == 1)
        llm = next(e for e in spans.values() if e["node"] == "llm" and not e.get("active"))
        self.assertIn("1 条 system 语气", context["title"])
        self.assertIn("简洁干练（concise）", context["payload"]["output"])
        self.assertEqual(context["payload"]["input"]["messages"][0]["role"], "system")
        self.assertEqual(llm["payload"]["input"]["messages"], capture[0])
        self.assertEqual([m["role"] for m in events["commit"][0]["messages"]], ["user", "assistant"])
        self.assertEqual(events["done"][0]["tone_id"], "concise")

    async def test_unknown_tone_falls_back_without_system(self):
        events: dict = {}
        with patch.dict(os.environ, {"DEFAULT_TONE_ID": "default"}), \
             patch("agent.runner.DeepSeekClient.stream_chat", _stream_factory()):
            async for kind, data in run_agent("本轮问题", tone_id="no-such-tone"):
                events.setdefault(kind, []).append(data)
        self.assertEqual([m["role"] for m in events["commit"][0]["messages"]], ["user", "assistant"])
        self.assertEqual(events["done"][0]["tone_id"], "default")

    async def test_tool_call_chain_keeps_system_out_of_commit(self):
        capture: list = []
        fake_stream, fake_tool = _tool_stream_factory(capture)
        events: dict = {}
        with patch.dict(os.environ, {"DEFAULT_TONE_ID": "default"}), \
             patch("agent.runner.DeepSeekClient.stream_chat", fake_stream), \
             patch("agent.runner.call_tool", fake_tool):
            async for kind, data in run_agent("北京天气", tone_id="industrial"):
                events.setdefault(kind, []).append(data)

        self.assertEqual(capture[0][0]["role"], "system")
        self.assertEqual(capture[1][0]["role"], "system")
        msgs = events["commit"][0]["messages"]
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "tool", "assistant"])
        self.assertEqual(msgs[1]["tool_calls"][0]["id"], msgs[2]["tool_call_id"])
        self.assertEqual(events["done"][0]["tone_id"], "industrial")


class ServerToneIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        server.session_store.clear()

    def tearDown(self):
        server.session_store.clear()

    async def test_health_exposes_tone_catalog(self):
        with patch.dict(os.environ, {"DEFAULT_TONE_ID": "friendly"}):
            body = await server.health()
        self.assertEqual(body["default_tone_id"], "friendly")
        self.assertEqual([t["id"] for t in body["tones"]], list(TONE_PRESETS))
        self.assertNotIn("system", body["tones"][0])

    async def test_multi_turn_reinjects_system_without_history_pollution(self):
        capture: list = []
        with patch.dict(os.environ, {
            "DEFAULT_TONE_ID": "default", "SESSION_TRIM_ENABLED": "disabled",
        }), patch("agent.runner.DeepSeekClient.stream_chat", _stream_factory("回答", capture)):
            r1 = await server.chat(server.ChatRequest(message="Q1", tone_id="formal"))
            sid = r1["session_id"]
            r2 = await server.chat(server.ChatRequest(message="Q2", session_id=sid, tone_id="formal"))

        self.assertEqual(r1["tone_id"], "formal")
        self.assertEqual(r2["tone_id"], "formal")
        self.assertEqual(r2["turn"], 2)
        self.assertEqual([m["role"] for m in capture[1]], ["system", "user", "assistant", "user"])
        self.assertEqual(capture[1][0]["content"], TONE_PRESETS["formal"].system)
        stored = server.session_store.get(sid)
        self.assertEqual([m["role"] for m in stored.messages], ["user", "assistant", "user", "assistant"])
        self.assertEqual(stored.turns[0].start, 0)
        self.assertEqual(stored.turns[1].start, stored.turns[0].end)
        self.assertEqual(stored.turns[1].end, len(stored.messages))

    async def test_trim_evicts_first_turn_but_keeps_system(self):
        capture: list = []
        with patch.dict(os.environ, {
            "DEFAULT_TONE_ID": "default", "SESSION_TRIM_ENABLED": "enabled",
            "MAX_HISTORY_TURNS": "1", "MAX_HISTORY_CHARS": "48000",
        }), patch("agent.runner.DeepSeekClient.stream_chat", _stream_factory("回答", capture)):
            r1 = await server.chat(server.ChatRequest(message="Q1", tone_id="skeptical"))
            sid = r1["session_id"]
            await server.chat(server.ChatRequest(message="Q2", session_id=sid, tone_id="skeptical"))
            r3 = await server.chat(server.ChatRequest(message="Q3", session_id=sid, tone_id="skeptical"))

        self.assertEqual(capture[2][0], {"role": "system", "content": TONE_PRESETS["skeptical"].system})
        self.assertEqual([m["role"] for m in capture[2]], ["system", "user", "assistant", "user"])
        stored = server.session_store.get(sid)
        self.assertEqual([m["role"] for m in stored.messages], ["user", "assistant", "user", "assistant"])
        self.assertEqual(len(stored.turns), 2)  # 1 轮历史 + 当前轮
        self.assertEqual(stored.turns[0].start, 0)
        self.assertEqual(stored.turns[0].end, stored.turns[1].start)
        self.assertEqual(stored.turns[-1].end, len(stored.messages))
        self.assertEqual(r3["tone_id"], "skeptical")

    async def test_switch_tone_resets_session(self):
        capture: list = []
        with patch.dict(os.environ, {"DEFAULT_TONE_ID": "default", "SESSION_TRIM_ENABLED": "disabled"}), \
             patch("agent.runner.DeepSeekClient.stream_chat", _stream_factory("回答", capture)):
            r1 = await server.chat(server.ChatRequest(message="Q1", tone_id="concise"))
            sid = r1["session_id"]
            await server.reset_session(server.ResetRequest(session_id=sid))
            r2 = await server.chat(server.ChatRequest(message="Q2", tone_id="friendly"))

        self.assertNotEqual(r2["session_id"], sid)
        self.assertEqual(r2["tone_id"], "friendly")
        self.assertEqual([m["role"] for m in capture[1]], ["system", "user"])
        self.assertEqual(capture[1][0]["content"], TONE_PRESETS["friendly"].system)

    async def test_sse_done_carries_tone_id(self):
        with patch.dict(os.environ, {"DEFAULT_TONE_ID": "default", "SESSION_TRIM_ENABLED": "disabled"}), \
             patch("agent.runner.DeepSeekClient.stream_chat", _stream_factory("回答")):
            resp = await server.chat_stream(server.ChatRequest(message="Q1", tone_id="industrial"))
            body = ""
            async for chunk in resp.body_iterator:
                body += chunk
        self.assertNotIn("event: commit", body)
        self.assertIn('"tone_id": "industrial"', body)


class FrontendToneContractTests(unittest.TestCase):
    def test_markup_and_request_wiring(self):
        from agent.config import ROOT
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="toneSelect"', html)
        self.assertIn('id="toneDesc"', html)
        self.assertIn('id="metaTone"', html)
        self.assertIn("tone_id: LIVE_SESSION.toneId", html)
        self.assertIn("TONE ${esc(opts.toneLabel", html)
        self.assertIn("$('toneSelect').addEventListener('change'", html)
        self.assertIn("renderToneSelect()", html)


if __name__ == "__main__":
    unittest.main()
