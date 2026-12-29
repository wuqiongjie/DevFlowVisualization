"""L1 子 Agent（同步串行委派）测试：不调用真实 DeepSeek / MCP。"""
from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from agent import server
from agent.deepseek import DeepSeekError
from agent.runner import run_agent
from agent.subagent import DELEGATE_TOOL_NAME, SUBAGENTS
from agent.trace import estimate_cost, make_event


def _call(name: str, arguments: dict, call_id: str = "call_1") -> dict:
    return {"id": call_id, "name": name, "arguments": arguments}


def _fake_stream_factory(steps: list[dict], calls: list[dict] | None = None):
    """按模型调用顺序产出模拟流；记录每次 stream_chat 收到的 messages/tools。"""
    cursor = {"n": 0}

    async def fake_stream(_self, messages, tools=None):
        i = cursor["n"]
        cursor["n"] += 1
        if calls is not None:
            calls.append({
                "messages": [dict(m) for m in messages],
                "tools": [dict(t) for t in (tools or [])],
            })
        step = steps[i] if i < len(steps) else {"answer": "（未脚本化回答）"}
        if step.get("error"):
            raise DeepSeekError(step["error"])
        if step.get("reasoning"):
            yield {"type": "reasoning", "content": step["reasoning"]}
        if step.get("delta_parts"):
            for part in step["delta_parts"]:
                yield {"type": "delta", "content": part}
        elif step.get("answer"):
            yield {"type": "delta", "content": step["answer"]}
        usage = step.get("usage") or {"prompt_tokens": 10, "completion_tokens": 5}
        if step.get("tool_calls"):
            yield {"type": "tool_calls", "calls": step["tool_calls"], "usage": usage, "model": "fake"}
        else:
            yield {"type": "usage", "usage": usage, "model": "fake"}

    return fake_stream


def _run(message: str, **kwargs):
    return run_agent(message, mcp=FakeMCP(), **kwargs)


def _collect(events):
    out: dict[str, list] = {}
    for kind, data in events:
        out.setdefault(kind, []).append(data)
    return out


def _spans_by_seq(events: dict[str, list]) -> dict[int, dict]:
    spans: dict[int, dict] = {}
    for item in events.get("span", []):
        spans[item["seq"]] = item["event"]
    return spans


class FakeMCP:
    """模拟已连接的 MCP 工具清单（不启动 stdio 子进程）。"""

    def __init__(self):
        self.tool_names = [
            "fs_read_text_file", "fs_list_directory", "fs_directory_tree",
            "fs_search_files", "fs_get_file_info", "fs_list_allowed_directories", "fetch",
        ]
        self.schemas = [
            {"type": "function", "function": {"name": n, "description": n, "parameters": {"type": "object"}}}
            for n in self.tool_names
        ]
        self.tool_nodes = {n: ("tool:fetch" if n == "fetch" else "tool:fs") for n in self.tool_names}
        self.tool_labels = {n: ("mcp:fetch / fetch" if n == "fetch" else f"mcp:filesystem / {n}") for n in self.tool_names}
        self.tool_titles = {n: "MCP 文件读取" if n == "fs_read_text_file" else "MCP 工具" for n in self.tool_names}
        self.tool_arg_keys = {n: ("url" if n == "fetch" else "path") for n in self.tool_names}
        self.init_reports = [{"server_key": "filesystem", "command": ["npx"]}]
        self.startup_errors = {}
        self._routes = {n: ("fetch" if n == "fetch" else "filesystem", n) for n in self.tool_names}

    def mcp_route(self, name: str):
        return self._routes.get(name)

    async def call_tool(self, name: str, arguments: dict):
        return {"ok": True, "server": "filesystem", "tool": name, "text": "# README"}


async def _fake_tool(name, arguments, settings=None):
    if name == "fs_read_text_file":
        return {"ok": True, "text": "# DevFlowVisualization\n快速启动：uvicorn agent.server:app"}
    return {"ok": False, "error": f"未知工具：{name}"}


class SubagentL1Tests(unittest.IsolatedAsyncioTestCase):
    async def test_delegate_schema_and_tool_whitelist(self):
        calls: list[dict] = []
        steps = [
            {"tool_calls": [_call(DELEGATE_TOOL_NAME, {"agent": "doc_reader", "task": "读取 README.md 前 60 行总结启动方式"}, "c1")],
             "usage": {"prompt_tokens": 100, "completion_tokens": 40}},
            {"tool_calls": [_call("fs_read_text_file", {"path": "README.md"}, "c2")],
             "usage": {"prompt_tokens": 30, "completion_tokens": 10}},
            {"answer": "README 摘要：使用 uvicorn 启动。",
             "usage": {"prompt_tokens": 40, "completion_tokens": 20}},
            {"answer": "项目通过 uvicorn agent.server:app 启动。",
             "usage": {"prompt_tokens": 200, "completion_tokens": 80}},
        ]
        with patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream_factory(steps, calls)), \
             patch("agent.runner.call_tool", _fake_tool):
            events = _collect([x async for x in _run("总结 README.md 启动方式")])

        root_tools = {t["function"]["name"] for t in calls[0]["tools"]}
        self.assertIn(DELEGATE_TOOL_NAME, root_tools)
        self.assertIn("get_weather", root_tools)
        child_tools = [{t["function"]["name"] for t in c["tools"]} for c in calls[1:3]]
        expected = set(SUBAGENTS["doc_reader"].tools)
        for toolset in child_tools:
            self.assertEqual(toolset, expected)
            self.assertNotIn(DELEGATE_TOOL_NAME, toolset)
        self.assertEqual(calls[1]["messages"][0]["role"], "system")
        self.assertIn("文档阅读员", calls[1]["messages"][0]["content"])

    async def test_child_context_isolation(self):
        calls: list[dict] = []
        history = [
            {"role": "user", "content": "上一轮问题"},
            {"role": "assistant", "content": "上一轮回答"},
        ]
        steps = [
            {"tool_calls": [_call(DELEGATE_TOOL_NAME, {"agent": "weather_analyst", "task": "查询北京天气"}, "c1")]},
            {"answer": "北京晴，18℃，未来三天无雨。", "reasoning": "仅使用工具数据"},
            {"answer": "北京天气晴好。"},
        ]
        with patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream_factory(steps, calls)), \
             patch("agent.runner.call_tool", _fake_tool):
            events = _collect([x async for x in _run("再查一下北京天气", history=history, turn=2)])

        self.assertEqual([m["role"] for m in calls[1]["messages"]], ["system", "user"])
        self.assertEqual(calls[1]["messages"][1]["content"], "查询北京天气")
        self.assertEqual(len(calls[0]["messages"]), 3)
        commit_msgs = events["commit"][0]["messages"]
        self.assertNotIn("system", [m["role"] for m in commit_msgs])
        self.assertEqual(commit_msgs[0]["content"], "上一轮问题")
        self.assertEqual(commit_msgs[-1], {"role": "assistant", "content": "北京天气晴好。"})

    async def test_parent_and_child_share_seq_and_monotonic_off(self):
        calls: list[dict] = []
        steps = [
            {"tool_calls": [_call(DELEGATE_TOOL_NAME, {"agent": "doc_reader", "task": "读取 README.md"}, "c1")]},
            {"tool_calls": [_call("fs_read_text_file", {"path": "README.md"}, "c2")]},
            {"answer": "README 摘要"},
            {"answer": "最终回答"},
        ]
        with patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream_factory(steps, calls)), \
             patch("agent.runner.call_tool", _fake_tool):
            events = _collect([x async for x in _run("读取 README.md")])

        spans = _spans_by_seq(events)
        self.assertEqual(sorted(spans), list(range(1, len(spans) + 1)))
        offs = [spans[s]["off"] for s in sorted(spans)]
        self.assertEqual(offs, sorted(offs))
        self.assertEqual(len(set(offs)), len(offs))
        child_events = [e for e in spans.values() if e.get("agentId")]
        self.assertTrue(child_events)
        self.assertTrue(all(e.get("depth") == 1 and e.get("parentSeq") for e in child_events))
        self.assertEqual(len({e["parentSeq"] for e in child_events}), 1)
        root_llm = [e for e in spans.values() if e["kind"] == "llm" and not e.get("agentId")]
        self.assertEqual(len(root_llm), 2)

    async def test_delegate_boundary_double_frame(self):
        calls: list[dict] = []
        steps = [
            {"tool_calls": [_call(DELEGATE_TOOL_NAME, {"agent": "doc_reader", "task": "读取 README.md"}, "c1")]},
            {"answer": "README 摘要：uvicorn 启动"},
            {"answer": "根据文档，运行 uvicorn。"},
        ]
        with patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream_factory(steps, calls)), \
             patch("agent.runner.call_tool", _fake_tool):
            events = _collect([x async for x in _run("读取 README.md")])

        frames = [item for item in events["span"] if item["event"]["kind"] == "subagent"]
        self.assertEqual(len(frames), 2)
        self.assertEqual(frames[0]["seq"], frames[1]["seq"])
        self.assertTrue(frames[0]["event"].get("active"))
        self.assertFalse(frames[1]["event"].get("active"))
        self.assertEqual(frames[0]["event"]["node"], "agent:child")
        self.assertIn("委派子 Agent", frames[0]["event"]["title"])
        output = json.dumps(frames[1]["event"]["payload"]["output"], ensure_ascii=False)
        self.assertIn("README 摘要：uvicorn 启动", output)
        self.assertIn("cost_cny", output)
        child = next(item["event"] for item in events["span"] if item["event"].get("agentId"))
        self.assertEqual(child["parentSeq"], frames[0]["seq"])
        self.assertEqual(child["depth"], 1)
        self.assertEqual(child["agentId"], "sub-1-doc_reader")
        self.assertEqual(child["agentName"], "文档阅读员")

    async def test_commit_closes_tool_call_chain(self):
        calls: list[dict] = []
        steps = [
            {"tool_calls": [_call(DELEGATE_TOOL_NAME, {"agent": "doc_reader", "task": "读取 README.md"}, "c1")]},
            {"answer": "README 摘要"},
            {"answer": "最终回答"},
        ]
        with patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream_factory(steps, calls)), \
             patch("agent.runner.call_tool", _fake_tool):
            events = _collect([x async for x in _run("读取 README.md")])

        msgs = events["commit"][0]["messages"]
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "tool", "assistant"])
        self.assertEqual(msgs[1]["tool_calls"][0]["id"], msgs[2]["tool_call_id"])
        self.assertFalse(any("README 摘要" == m.get("content") and m["role"] == "assistant" for m in msgs[:-1]))
        tool_result = json.loads(msgs[2]["content"])
        self.assertTrue(tool_result["ok"])
        self.assertEqual(tool_result["summary"], "README 摘要")

    async def test_cost_and_usage_aggregation(self):
        calls: list[dict] = []
        steps = [
            {"tool_calls": [_call(DELEGATE_TOOL_NAME, {"agent": "doc_reader", "task": "读取 README.md"}, "c1")],
             "usage": {"prompt_tokens": 100, "completion_tokens": 40}},
            {"tool_calls": [_call("fs_read_text_file", {"path": "README.md"}, "c2")],
             "usage": {"prompt_tokens": 30, "completion_tokens": 10}},
            {"answer": "README 摘要",
             "usage": {"prompt_tokens": 40, "completion_tokens": 20}},
            {"answer": "最终回答",
             "usage": {"prompt_tokens": 200, "completion_tokens": 80}},
        ]
        with patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream_factory(steps, calls)), \
             patch("agent.runner.call_tool", _fake_tool):
            events = _collect([x async for x in _run("读取 README.md")])

        spans = _spans_by_seq(events)
        span_cost = round(sum(e["span"]["cost"] for e in spans.values() if e.get("span")), 6)
        span_in = sum(e["span"]["input"] for e in spans.values() if e.get("span"))
        span_out = sum(e["span"]["output"] for e in spans.values() if e.get("span"))
        done = events["done"][0]
        commit = events["commit"][0]
        self.assertEqual(done["cost_cny"], span_cost)
        self.assertEqual(done["usage"]["prompt_tokens"], span_in)
        self.assertEqual(done["usage"]["completion_tokens"], span_out)
        self.assertEqual(done["usage"]["prompt_tokens"], 370)
        self.assertEqual(done["usage"]["completion_tokens"], 150)
        self.assertEqual(commit["cost_cny"], done["cost_cny"])
        self.assertEqual(commit["usage"], done["usage"])
        self.assertEqual(len(done["subagents"]), 1)
        self.assertEqual(done["subagents"][0]["agent"], "doc_reader")
        self.assertIn("delegate_task:doc_reader", done["tools"])

    async def test_invalid_agent_and_child_error(self):
        # 未知角色：不产生子事件，主 Agent 降级回答
        calls: list[dict] = []
        steps = [
            {"tool_calls": [_call(DELEGATE_TOOL_NAME, {"agent": "no_such_role", "task": "x"}, "c1")]},
            {"answer": "抱歉，没有该角色。"},
        ]
        with patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream_factory(steps, calls)), \
             patch("agent.runner.call_tool", _fake_tool):
            events = _collect([x async for x in _run("委派不存在角色")])

        boundary = [item["event"] for item in events["span"] if item["event"]["kind"] == "subagent"][-1]
        self.assertTrue(boundary["error"])
        self.assertIn("未知子 Agent", boundary["errorDesc"])
        self.assertFalse(any(e.get("agentId") for item in events["span"] for e in [item["event"]]))
        self.assertEqual(events["done"][0]["answer"], "抱歉，没有该角色。")
        self.assertEqual(events["done"][0]["subagents"], [])

        # 子模型报错：转为 ok=false 回填，主请求不中断
        calls2: list[dict] = []
        steps2 = [
            {"tool_calls": [_call(DELEGATE_TOOL_NAME, {"agent": "weather_analyst", "task": "查询北京天气"}, "c1")]},
            {"error": "上游模型超时"},
            {"answer": "子任务失败，改为直接说明。"},
        ]
        with patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream_factory(steps2, calls2)), \
             patch("agent.runner.call_tool", _fake_tool):
            events2 = _collect([x async for x in _run("查询北京天气")])

        self.assertNotIn("error", events2)
        boundary2 = [item["event"] for item in events2["span"] if item["event"]["kind"] == "subagent"][-1]
        self.assertTrue(boundary2["error"])
        self.assertIn("上游模型超时", boundary2["errorDesc"])
        self.assertEqual(events2["done"][0]["answer"], "子任务失败，改为直接说明。")
        self.assertFalse(events2["done"][0]["subagents"][0]["ok"])

    async def test_no_recursion(self):
        calls: list[dict] = []
        steps = [
            {"tool_calls": [_call(DELEGATE_TOOL_NAME, {"agent": "doc_reader", "task": "读取 README.md"}, "c1")]},
            {"tool_calls": [_call(DELEGATE_TOOL_NAME, {"agent": "weather_analyst", "task": "查天气"}, "c2")]},
            {"answer": "子 Agent 摘要"},
            {"answer": "最终回答"},
        ]
        with patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream_factory(steps, calls)), \
             patch("agent.runner.call_tool", _fake_tool):
            events = _collect([x async for x in _run("读取 README.md")])

        boundary_count = sum(1 for item in events["span"] if item["event"]["kind"] == "subagent")
        self.assertEqual(boundary_count, 2)  # 仅 active + 终态双帧，无二级委派
        self.assertEqual(len(events["done"][0]["subagents"]), 1)
        agent_ids = {item["event"].get("agentId") for item in events["span"]}
        self.assertEqual(agent_ids, {"sub-1-doc_reader", None})
        child_tools = [
            item["event"] for item in events["span"]
            if item["event"].get("agentId") and item["event"]["kind"] == "tool" and not item["event"].get("active")
        ]
        self.assertEqual(len(child_tools), 1)
        self.assertIn("未知工具：delegate_task", child_tools[0]["errorDesc"])

    async def test_serial_multiple_delegations_share_one_seq_and_id_sequence(self):
        calls: list[dict] = []
        steps = [
            {"tool_calls": [_call(DELEGATE_TOOL_NAME, {"agent": "doc_reader", "task": "读取 README.md"}, "c1")]},
            {"answer": "README 摘要"},
            {"tool_calls": [_call(DELEGATE_TOOL_NAME, {"agent": "weather_analyst", "task": "查询北京天气"}, "c2")]},
            {"answer": "北京晴"},
            {"answer": "综合回答"},
        ]
        with patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream_factory(steps, calls)), \
             patch("agent.runner.call_tool", _fake_tool):
            events = _collect([x async for x in _run("读取 README.md 并查北京天气")])

        spans = _spans_by_seq(events)
        self.assertEqual(sorted(spans), list(range(1, len(spans) + 1)))
        child_ids = []
        for seq in sorted(spans):
            ev = spans[seq]
            if ev.get("agentId") and ev["agentId"] not in child_ids:
                child_ids.append(ev["agentId"])
        self.assertEqual(child_ids, ["sub-1-doc_reader", "sub-2-weather_analyst"])
        self.assertEqual(len(events["done"][0]["subagents"]), 2)
        self.assertEqual(events["done"][0]["subagents"][1]["agentId"], "sub-2-weather_analyst")

    async def test_subagent_delta_and_reasoning_are_tagged(self):
        calls: list[dict] = []
        steps = [
            {"tool_calls": [_call(DELEGATE_TOOL_NAME, {"agent": "weather_analyst", "task": "查询北京天气"}, "c1")]},
            {"answer": "北京晴", "reasoning": "子思考", "delta_parts": ["北京", "晴"]},
            {"answer": "主回答", "delta_parts": ["主", "回答"]},
        ]
        with patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream_factory(steps, calls)), \
             patch("agent.runner.call_tool", _fake_tool):
            events = _collect([x async for x in _run("查询北京天气")])

        child_deltas = [d for d in events["delta"] if d.get("agentId")]
        root_deltas = [d for d in events["delta"] if not d.get("agentId")]
        self.assertEqual("".join(d["content"] for d in child_deltas), "北京晴")
        self.assertEqual("".join(d["content"] for d in root_deltas), "主回答")
        child_reasoning = [r for r in events["reasoning"] if r.get("agentId")]
        self.assertEqual(child_reasoning, [{"content": "子思考", "agentId": "sub-1-weather_analyst"}])
        child_phases = [p for p in events["phase"] if p.get("agentId")]
        self.assertTrue(child_phases)
        self.assertTrue(any(p["phase"] == "subagent_call" and not p.get("agentId") for p in events["phase"]))

    async def test_server_health_and_nonstream_answer_isolate_child_delta(self):
        calls: list[dict] = []
        steps = [
            {"tool_calls": [_call(DELEGATE_TOOL_NAME, {"agent": "weather_analyst", "task": "查询北京天气"}, "c1")]},
            {"answer": "子内部摘要不可见", "delta_parts": ["子内部", "摘要"]},
            {"answer": "主最终回答", "delta_parts": ["主最终", "回答"]},
        ]
        health = await server.health()
        self.assertIn(DELEGATE_TOOL_NAME, health["tools"])
        self.assertIn("weather_analyst", health["subagents"])

        with patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream_factory(steps, calls)), \
             patch("agent.runner.call_tool", _fake_tool):
            result = await server.chat(server.ChatRequest(message="查询北京天气"))
        self.assertEqual(result["answer"], "主最终回答")
        self.assertEqual(len(result["subagents"]), 1)
        self.assertNotIn("子内部", result["answer"])
        server.session_store.clear()


class TraceEventContractTests(unittest.TestCase):
    def test_make_event_omits_default_agent_fields(self):
        ev = make_event(1, node="llm", kind="llm", title="t", desc="d", off=1, dur=1)
        for key in ("agentId", "parentSeq", "depth", "agentName"):
            self.assertNotIn(key, ev)
        child = make_event(
            2, node="llm", kind="llm", title="t", desc="d", off=1, dur=1,
            agentId="sub-1-doc_reader", parentSeq=6, depth=1, agentName="文档阅读员",
        )
        self.assertEqual(child["agentId"], "sub-1-doc_reader")
        self.assertEqual(child["parentSeq"], 6)
        self.assertEqual(child["depth"], 1)
        self.assertEqual(child["agentName"], "文档阅读员")

    def test_estimate_cost_helper(self):
        from agent.config import get_settings
        usage = {"prompt_tokens": 1000, "completion_tokens": 500, "prompt_cache_hit_tokens": 200}
        self.assertGreater(estimate_cost(get_settings(), usage), 0)


if __name__ == "__main__":
    unittest.main()
