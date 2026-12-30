"""多轮对话 + 工具调用 + L1 子 Agent 委派：统一产出 Span/Event 轨迹与回答增量。"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from .config import Settings, get_settings
from .deepseek import DeepSeekClient, DeepSeekError
from .mcp_client import MCPManager
from .presets import resolve_tone, resolved_tone_id
from .subagent import DELEGATE_SCHEMA, DELEGATE_TOOL_NAME, SUBAGENTS, _run_subagent
from .tools import TOOL_LABELS, TOOL_NODES, TOOL_SCHEMAS, call_tool
from .trace import build_llm_span, clip, estimate_cost, make_event, truncate

MAX_TOOL_ROUNDS = 10


@dataclass
class _Timeline:
    """主/子 Agent 共享的 seq 与单调时间轴，通过引用共享避免 replace() 造成序号碰撞。"""

    seq: int = 0
    last_off: float = -1.0
    sub_seq: int = 0


@dataclass
class RunContext:
    """主/子 Agent 共享的执行上下文：seq 与时间轴全局唯一，父子血缘随事件透传。"""

    s: Settings
    client: DeepSeekClient
    mcp: MCPManager | None
    started: float
    timeline: _Timeline = field(default_factory=_Timeline)
    turn: int = 1
    agent_id: str | None = None       # None 表示主 Agent
    agent_name: str = ""
    parent_seq: int | None = None
    depth: int = 0
    sub_calls: list[dict[str, Any]] = field(default_factory=list)
    sub_usage: dict[str, int] = field(default_factory=lambda: {
        "prompt_tokens": 0, "completion_tokens": 0,
    })
    sub_cost: float = 0.0

    @property
    def seq(self) -> int:
        return self.timeline.seq

    @property
    def last_off(self) -> float:
        return self.timeline.last_off

    @property
    def sub_seq(self) -> int:
        return self.timeline.sub_seq

    def elapsed(self) -> float:
        """单调递增的毫秒时间轴，避免相邻事件在时间线上重叠。"""
        cur = (time.perf_counter() - self.started) * 1000
        self.timeline.last_off = max(cur, self.timeline.last_off + 1.0)
        return self.timeline.last_off

    def next_seq(self) -> int:
        self.timeline.seq += 1
        return self.timeline.seq

    def next_sub_id(self) -> int:
        self.timeline.sub_seq += 1
        return self.timeline.sub_seq

    def event_kwargs(self) -> dict[str, Any]:
        """返回 agentId/agentName/parentSeq/depth；主 Agent 时不写来源字段。"""
        if not self.depth:
            return {}
        return {
            "agentId": self.agent_id,
            "parentSeq": self.parent_seq,
            "depth": self.depth,
            "agentName": self.agent_name or None,
        }

    def emit_phase(self, phase: str, **data: Any) -> tuple[str, dict[str, Any]]:
        """统一注入对话轮次 turn；子事件携带 agentId 供前端隔离主状态机。"""
        payload: dict[str, Any] = {"phase": phase, "turn": self.turn}
        if self.agent_id:
            payload["agentId"] = self.agent_id
        payload.update(data)
        return ("phase", payload)


def _visible_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """将实际请求 messages 做可视化截断，保持与 DeepSeekClient.payload 一致。"""
    out: list[dict[str, Any]] = []
    for msg in messages:
        item = dict(msg)
        if isinstance(item.get("content"), str):
            item["content"] = clip(item["content"])
        if isinstance(item.get("tool_calls"), list):
            item["tool_calls"] = [
                {
                    "id": tc.get("id"),
                    "type": tc.get("type", "function"),
                    "function": {
                        "name": (tc.get("function") or {}).get("name", ""),
                        "arguments": clip(str((tc.get("function") or {}).get("arguments", ""))),
                    },
                }
                for tc in item["tool_calls"]
            ]
        out.append(item)
    return out


def _llm_payload(
    client: DeepSeekClient,
    messages: list[dict[str, Any]],
    stream: bool,
    tools: list[dict[str, Any]],
) -> dict[str, Any]:
    body = client.payload(messages, stream=stream, tools=tools)
    body["messages"] = _visible_messages(body["messages"])
    return body


async def _execute_loop(
    ctx: RunContext,
    messages: list[dict[str, Any]],
    schemas: list[dict[str, Any]],
    *,
    max_rounds: int = MAX_TOOL_ROUNDS,
    meta: dict[str, Any] | None = None,
    history_len: int = 0,
    mcp_tools_len: int = 0,
    memory_recall: dict[str, Any] | None = None,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """主/子 Agent 共用的推理与工具循环；末尾以内部 loop_result 交出本层汇总。"""
    emit_kwargs = ctx.event_kwargs()
    is_child = ctx.depth > 0
    prefix = f"子 Agent（{ctx.agent_name}）· " if is_child else ""

    def llm_event(
        seq_no: int,
        round_no: int,
        off: float,
        dur: float,
        *,
        usage: dict[str, Any] | None = None,
        cost: float = 0.0,
        reasoning: str = "",
        answer: str = "",
        tool_calls: list[dict[str, Any]] | None = None,
        active: bool = False,
        error_desc: str | None = None,
    ) -> dict[str, Any]:
        title = (
            f"大模型推理 #{round_no} · 调用失败"
            if error_desc
            else (
                f"大模型推理 #{round_no} · 正在决策"
                if active
                else (
                    f"大模型推理 #{round_no} · 请求调用 {', '.join(c['name'] for c in tool_calls)}"
                    if tool_calls
                    else f"大模型推理 #{round_no} · {ctx.s.model}"
                )
            )
        )
        desc = (
            error_desc
            or ("按模型决策选择工具或直接回答，流式接收生成结果。"
                if active
                else (
                    "模型决定调用工具获取实时数据，随后回填上下文继续推理。"
                    if tool_calls
                    else "模型基于上下文生成最终回答，已统计真实 token 用量。"
                ))
        )
        if error_desc:
            output = error_desc
        elif active:
            output = "等待模型流式输出…"
        elif tool_calls:
            output = clip(json.dumps(tool_calls, ensure_ascii=False, indent=2))
        else:
            output = clip(answer) or "（模型未返回文本内容）"
        return make_event(
            seq_no, node="llm", kind="llm", loop=round_no,
            title=prefix + title, desc=desc, off=off, dur=dur,
            span=build_llm_span(
                ctx.s, usage=usage, cost=cost, reasoning=reasoning,
                agent_name=ctx.agent_name or None,
            ),
            payload={
                "input": _llm_payload(ctx.client, messages, stream=True, tools=schemas),
                "output": output,
            },
            error=bool(error_desc), error_desc=error_desc, active=active,
            **emit_kwargs,
        )

    if not is_child:
        # 01 用户提问
        off0 = ctx.elapsed()
        yield ("span", {"seq": ctx.next_seq(), "event": make_event(
            ctx.seq, node="user", kind="user",
            title=f"用户提问 · {truncate(messages[-1]['content'])}",
            desc=f"输入一条自然语言任务，启动第 {ctx.turn} 轮对话（支持历史上下文、天气 / MCP 工具与子 Agent 委派）。",
            off=off0, dur=ctx.elapsed() - off0,
            payload={
                "input": clip(messages[-1]["content"]),
                "output": f"已入队 1 条 user 消息（{len(messages[-1]['content'])} 字符）。",
            },
        )})

        # 02 长期记忆召回（本地检索单帧终态，0 LLM token；仅主分支展示，不进子 Agent）
        if memory_recall is not None:
            recall_items = list(memory_recall.get("items") or [])
            hit_total = int(memory_recall.get("hit_count") or 0)
            chars = int(memory_recall.get("chars") or sum(len(it.get("content", "")) for it in recall_items))
            dur_ms = float(memory_recall.get("dur_ms") or 0.0)
            mem_out_items = [
                {k: it.get(k) for k in ("id", "kind", "content", "pinned", "source_session", "score")}
                for it in recall_items
            ]
            recall_title = (
                f"记忆召回 · 命中 {hit_total} 条，注入 {len(recall_items)} 条（{chars} 字符）"
                if recall_items else "记忆召回 · 未命中相关事实"
            )
            off_r = ctx.elapsed()
            yield ("span", {"seq": ctx.next_seq(), "event": make_event(
                ctx.seq, node="memory:recall", kind="memory", loop=1,
                title=recall_title,
                desc=(
                    "按当前提问在 memories 表检索（FTS5 + 关键词，0 次模型调用），"
                    f"耗时 {dur_ms:.1f} ms，以临时 system 注入且不落会话历史。"
                ),
                off=off_r, dur=max(1.0, dur_ms),
                ctx=f"命中 {hit_total} 条 / 注入 {len(recall_items)} 条",
                payload={
                    "input": {
                        "query": truncate(str(memory_recall.get("query") or messages[-1]["content"]), 500),
                        "top_k": int(memory_recall.get("top_k") or 0),
                        "max_chars": int(memory_recall.get("max_chars") or 0),
                        "candidates": int(memory_recall.get("candidate_count") or 0),
                    },
                    "output": {
                        "hit_count": hit_total,
                        "injected_count": len(recall_items),
                        "chars": chars,
                        "memories": mem_out_items,
                    },
                },
            )})

        # 03 上下文与工具清单
        off1 = ctx.elapsed()
        info = meta or {}
        history_turns = int(info.get("history_turns") or 0)
        history_chars = int(info.get("history_chars") or 0)
        trim_enabled = bool(info.get("trim_enabled"))
        evicted_turns = int(info.get("evicted_turns") or 0)
        truncated_tools = int(info.get("truncated_tools") or 0)
        preview_evicted = int(info.get("preview_evicted_turns") or 0)
        preview_truncated = int(info.get("preview_truncated_tools") or 0)
        preview_chars = int(info.get("preview_chars") or 0)
        tone_label = str(info.get("tone_label") or "")
        tone_key = str(info.get("tone_id") or "")
        memory_prefix = "1 条 system 记忆 + " if info.get("memory_injected") else ""
        tone_prefix = memory_prefix + ("1 条 system 语气 + " if info.get("tone_injected") else "")
        tone_note = f"当前语气预设：{tone_label}（{tone_key}）。" if tone_label else ""
        memory_ids = ", ".join(str(mid) for mid in (info.get("memory_ids") or [])[:10])
        memory_note = (
            f"已注入 {int(info.get('memory_count') or 0)} 条长期记忆"
            + (f"（{memory_ids}）。" if memory_ids else "。")
            if info.get("memory_injected") else ""
        )
        if trim_enabled:
            trim_note = f"裁剪已启用：淘汰 {evicted_turns} 轮、截断 {truncated_tools} 条工具消息，保留 {history_chars} 字符。"
        else:
            trim_note = (
                f"裁剪未启用（SESSION_TRIM_ENABLED=disabled），保留全部 {history_chars} 字符；"
                f"裁剪预览：若启用将淘汰 {preview_evicted} 轮、截断 {preview_truncated} 条工具消息，"
                f"保留 {preview_chars} 字符。"
            )
        mcp = ctx.mcp
        yield ("span", {"seq": ctx.next_seq(), "event": make_event(
            ctx.seq, node="context", kind="context",
            title=f"组装上下文 · {tone_prefix}{history_len} 条历史 + 1 条 user 消息 + {len(schemas)} 个工具",
            desc=(
                f"第 {ctx.turn} 轮对话：携带 {history_turns} 轮历史与工具声明"
                f"（get_weather + {mcp_tools_len} 个 MCP 工具 + 1 个委派元工具），会话状态由 SessionStore 维护。"
                f"{memory_note}{tone_note}"
            ),
            off=off1, dur=ctx.elapsed() - off1, ctx=f"{len(messages)} 条消息",
            payload={
                "input": {"messages": _visible_messages(messages), "tools": schemas},
                "output": (
                    f"上下文就绪：{history_turns} 轮历史（{history_len} 条消息）+ 当前 user，"
                    f"共 {len(messages)} 条消息；已注册 get_weather、{mcp_tools_len} 个 MCP 工具"
                    f"（{', '.join(mcp.tool_names) if mcp else ''}）与委派元工具 {DELEGATE_TOOL_NAME}。"
                    f"可用子 Agent 角色：{', '.join(SUBAGENTS.keys())}。{memory_note}{tone_note}{trim_note}"
                ),
            },
        )})

        # 03 MCP 握手与工具发现快照（来自服务启动阶段的 initialize + tools/list）
        if mcp is not None and (mcp.init_reports or mcp.startup_errors):
            off_m = ctx.elapsed()
            ok_names = [r["server_key"] for r in mcp.init_reports]
            yield ("span", {"seq": ctx.next_seq(), "event": make_event(
                ctx.seq, node="tool:mcp", kind="context",
                title=f"MCP 服务连接 · {len(ok_names)} 个已连接 / {len(mcp.tool_names)} 个工具可用",
                desc="通过 stdio 完成 MCP initialize 握手与 tools/list 发现；Filesystem 已按只读白名单过滤写工具。",
                off=off_m, dur=ctx.elapsed() - off_m, tool="MCP / initialize + tools/list",
                error=bool(mcp.startup_errors) and not mcp.init_reports,
                payload={
                    "input": {
                        "jsonrpc": "2.0",
                        "methods": ["initialize", "tools/list"],
                        "servers": [r["command"] for r in mcp.init_reports],
                    },
                    "output": clip(json.dumps(
                        {"connected": mcp.init_reports, "errors": mcp.startup_errors},
                        ensure_ascii=False, indent=2,
                    )),
                },
            )})
    else:
        # 子 Agent 独立上下文快照：不重复展示 user 提问与 MCP 握手
        off_ctx = ctx.elapsed()
        yield ("span", {"seq": ctx.next_seq(), "event": make_event(
            ctx.seq, node="context", kind="context", loop=1,
            title=f"子 Agent 上下文 · {ctx.agent_name} · {len(schemas)} 个白名单工具",
            desc=f"独立上下文仅含 [system, user] 两条消息与角色工具白名单，不继承主会话历史；委派 #{ctx.parent_seq}。",
            off=off_ctx, dur=ctx.elapsed() - off_ctx, ctx="2 条消息",
            payload={
                "input": {"messages": _visible_messages(messages), "tools": schemas},
                "output": (
                    f"子上下文就绪：{ctx.agent_id}，可用工具 "
                    f"{', '.join(item['function']['name'] for item in schemas) or '（无）'}。"
                ),
            },
            **emit_kwargs,
        )})

    answer = ""
    reasoning = ""
    usage: dict[str, Any] = {}
    total_usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0}
    total_cost = 0.0
    model = ctx.s.model
    tool_names: list[str] = []
    last_round = 1

    for round_no in range(1, max_rounds + 1):
        last_round = round_no
        seq_llm = ctx.next_seq()
        off_llm = ctx.elapsed()
        yield ("span", {"seq": seq_llm, "event": llm_event(
            seq_llm, round_no, off_llm, 1, active=True,
        )})
        yield ctx.emit_phase("thinking", round=round_no)

        parts: list[str] = []
        think_parts: list[str] = []
        calls: list[dict[str, Any]] = []
        round_usage: dict[str, Any] = {}
        round_model = model
        sent_reasoning_phase = False
        sent_delta_phase = False
        try:
            async for item in ctx.client.stream_chat(messages, tools=schemas):
                if item["type"] == "delta":
                    if not sent_delta_phase:
                        sent_delta_phase = True
                        yield ctx.emit_phase("generating", round=round_no)
                    parts.append(item["content"])
                    yield ("delta", {"content": item["content"], **({"agentId": ctx.agent_id} if is_child else {})})
                elif item["type"] == "reasoning":
                    if not sent_reasoning_phase:
                        sent_reasoning_phase = True
                        yield ctx.emit_phase("reasoning", round=round_no)
                    think_parts.append(item["content"])
                    yield ("reasoning", {"content": item["content"], **({"agentId": ctx.agent_id} if is_child else {})})
                elif item["type"] == "tool_planning":
                    yield ctx.emit_phase("tool_planning", round=round_no)
                elif item["type"] == "tool_calls":
                    calls = item["calls"]
                    round_usage = item.get("usage") or {}
                    round_model = item.get("model", model)
                elif item["type"] == "usage":
                    round_usage = item.get("usage") or {}
                    round_model = item.get("model", model)
        except DeepSeekError as exc:
            yield ("span", {"seq": seq_llm, "event": llm_event(
                seq_llm, round_no, off_llm, ctx.elapsed() - off_llm, error_desc=str(exc),
            )})
            yield ("loop_result", {
                "answer": "", "usage": total_usage, "cost_cny": round(total_cost, 6),
                "model": model, "loops": round_no, "tools": tool_names,
                "messages": messages, "error": str(exc),
            })
            if not is_child:
                yield ("error", {"message": str(exc)})
            return

        usage = round_usage or usage
        model = round_model
        text = "".join(parts)
        reasoning += "".join(think_parts)
        cost = estimate_cost(ctx.s, usage)
        total_cost += round(cost, 6)
        for key in ("prompt_tokens", "completion_tokens", "prompt_cache_hit_tokens"):
            total_usage[key] = int(total_usage.get(key) or 0) + int((usage or {}).get(key) or 0)
        if not (usage or {}).get("prompt_cache_hit_tokens") and isinstance((usage or {}).get("prompt_tokens_details"), dict):
            cached = int((usage or {}).get("prompt_tokens_details", {}).get("cached_tokens") or 0)
            if cached:
                total_usage["prompt_cache_hit_tokens"] = int(total_usage.get("prompt_cache_hit_tokens") or 0) + cached

        if calls and round_no <= max_rounds:
            if text and not is_child:
                # 工具决策轮若输出了前导文本，清除会话气泡，避免与最终回答拼接
                yield ("reset", {})
            yield ("span", {"seq": seq_llm, "event": llm_event(
                seq_llm, round_no, off_llm, ctx.elapsed() - off_llm,
                usage=usage, cost=cost, reasoning="".join(think_parts), tool_calls=calls,
            )})
            yield ("span", {"seq": ctx.next_seq(), "event": make_event(
                ctx.seq, node="context", kind="context", loop=round_no,
                title=f"工具参数回填上下文 · {len(calls)} 次调用",
                desc="将模型的 assistant.tool_calls 追加到消息序列，准备执行工具。",
                off=ctx.elapsed(), dur=1, ctx=f"{len(messages) + 1} 条消息",
                payload={
                    "input": {"tool_calls": calls},
                    "output": f"已追加 1 条 assistant 消息，包含 {len(calls)} 个工具调用请求。",
                },
                **emit_kwargs,
            )})
            messages.append({
                "role": "assistant",
                "content": text or None,
                "tool_calls": [
                    {
                        "id": c["id"],
                        "type": "function",
                        "function": {"name": c["name"], "arguments": json.dumps(c["arguments"], ensure_ascii=False)},
                    }
                    for c in calls
                ],
            })

            results: list[dict[str, Any]] = []
            for call in calls:
                name, arguments, call_id = call["name"], call["arguments"], call["id"]
                args = arguments if isinstance(arguments, dict) else {}

                # L1 委派边界：主 Agent 才可发起；共享 seq 双帧 upsert，子事件逐条透传
                if name == DELEGATE_TOOL_NAME and not is_child:
                    agent_key = str(args.get("agent") or "")
                    task = str(args.get("task") or "")
                    spec = SUBAGENTS.get(agent_key)
                    label = spec.label if spec else (agent_key or DELEGATE_TOOL_NAME)
                    seq_delegate = ctx.next_seq()
                    off_delegate = ctx.elapsed()
                    yield ("span", {"seq": seq_delegate, "event": make_event(
                        seq_delegate, node="agent:child", kind="subagent", loop=round_no,
                        title=f"委派子 Agent · {label} · {truncate(task, 36)}" if task else f"委派子 Agent · {label}",
                        desc=f"正在独立上下文中执行 {label}，仅回传摘要…",
                        off=off_delegate, dur=1, tool=label, channel="builtin", active=True,
                        payload={
                            "input": {"agent": agent_key, "task": task},
                            "output": "子 Agent 执行中，等待摘要…",
                        },
                        **emit_kwargs,
                    )})
                    yield ctx.emit_phase(
                        "subagent_call", round=round_no, agent=agent_key,
                        agentName=label, task=truncate(task, 80),
                    )

                    if spec is None:
                        result: dict[str, Any] = {
                            "ok": False, "agent": agent_key, "agentName": label,
                            "error": f"未知子 Agent 角色：{agent_key}。可用角色：{', '.join(SUBAGENTS.keys())}",
                        }
                    elif not task.strip():
                        result = {
                            "ok": False, "agent": spec.key, "agentName": label,
                            "error": "子任务描述 task 不能为空",
                        }
                    else:
                        async for child_kind, child_data in _run_subagent(
                            ctx, agent_key=agent_key, task=task,
                            parent_seq=seq_delegate, all_schemas=schemas,
                        ):
                            if child_kind == "subagent_result":
                                result = child_data
                            else:
                                yield child_kind, child_data

                    ok = bool(result.get("ok"))
                    desc = (
                        f"子 Agent {label} 在独立上下文中执行完毕，仅回传摘要"
                        f"（子循环 {result.get('loops', 0)} 圈，费用 ¥{float(result.get('cost_cny') or 0):.6f}）。"
                        if ok else f"委派 {label} 失败：{result.get('error', '未知错误')}"
                    )
                    yield ("span", {"seq": seq_delegate, "event": make_event(
                        seq_delegate, node="agent:child", kind="subagent", loop=round_no,
                        title=f"委派子 Agent · {label} · " + ("已完成" if ok else "（失败）"),
                        desc=desc, off=off_delegate, dur=ctx.elapsed() - off_delegate,
                        tool=label, channel="builtin", error=not ok,
                        error_desc=None if ok else str(result.get("error", "")),
                        payload={
                            "input": {"agent": agent_key, "task": task},
                            "output": clip(json.dumps(result, ensure_ascii=False, indent=2)),
                        },
                        **emit_kwargs,
                    )})
                    results.append({"tool_call_id": call_id, "name": name, "result": result})
                    tool_names.append(f"{DELEGATE_TOOL_NAME}:{spec.key}" if spec else DELEGATE_TOOL_NAME)
                    messages.append({
                        "role": "tool", "tool_call_id": call_id,
                        "content": json.dumps(result, ensure_ascii=False),
                    })
                    continue

                mcp_route = ctx.mcp.mcp_route(name) if ctx.mcp else None

                # 先确定展示元数据并推送 active Span 与 phase 信号，再真正执行工具，
                # 让前端在工具执行期间即可展示「调用 MCP / 调用工具」实时状态。
                if mcp_route is not None and ctx.mcp is not None:
                    server_key, mcp_tool = mcp_route
                    node = ctx.mcp.tool_nodes.get(name, "tool:mcp")
                    label = ctx.mcp.tool_labels.get(name, name)
                    arg_key = ctx.mcp.tool_arg_keys.get(name, "")
                    brief = str(args.get(arg_key) or "") if arg_key else ""
                    title_prefix = ctx.mcp.tool_titles.get(name, f"MCP {mcp_tool}")
                    base_title = f"{title_prefix} · {truncate(brief, 36)}" if brief else title_prefix
                    channel = "mcp"
                    active_desc = f"正在通过 stdio 向 {server_key} 发起 tools/call（{mcp_tool}），等待返回…"
                    input_payload: dict[str, Any] = {
                        "jsonrpc": "2.0", "method": "tools/call",
                        "params": {"name": mcp_tool, "arguments": args},
                    }
                    phase_data = {
                        "phase": "mcp_call", "round": round_no, "tool": name,
                        "server": server_key, "mcp_tool": mcp_tool, "label": label, "brief": brief,
                    }
                elif name == "get_weather":
                    node, label = TOOL_NODES[name], TOOL_LABELS[name]
                    city = args.get("city", "")
                    base_title = f"天气查询 · {city or '参数缺失'}"
                    brief = str(city or "")
                    channel = "builtin"
                    active_desc = f"正在调用 {label}（Open-Meteo 天气接口），等待返回…"
                    input_payload = {"name": name, "arguments": args}
                    phase_data = {
                        "phase": "tool_call", "round": round_no, "tool": name,
                        "label": label, "brief": brief, "arguments": args,
                    }
                else:
                    node, label = "tool:other", name
                    base_title = f"工具调用 · {name}"
                    brief = ""
                    channel = "builtin"
                    active_desc = f"正在调用工具 {name}…"
                    input_payload = {"name": name, "arguments": args}
                    phase_data = {
                        "phase": "tool_call", "round": round_no, "tool": name,
                        "label": label, "brief": brief, "arguments": args,
                    }

                seq_tool = ctx.next_seq()
                off_tool = ctx.elapsed()
                yield ("span", {"seq": seq_tool, "event": make_event(
                    seq_tool, node=node, kind="tool", loop=round_no,
                    title=base_title, desc=active_desc,
                    off=off_tool, dur=1, tool=label, channel=channel, active=True,
                    payload={"input": input_payload, "output": "工具执行中，等待返回结果…"},
                    **emit_kwargs,
                )})
                phase = phase_data.pop("phase")
                yield ctx.emit_phase(phase, **phase_data)

                if mcp_route is not None and ctx.mcp is not None:
                    server_key, mcp_tool = mcp_route
                    result = await ctx.mcp.call_tool(name, args)
                    desc = (
                        f"通过 stdio 向 {server_key} 发起 tools/call（{mcp_tool}），"
                        + ("执行成功。" if result.get("ok") else str(result.get("error", "执行失败")))
                    )
                elif name == "get_weather":
                    result = await call_tool(name, args, ctx.s)
                    desc = f"调用 {label}({json.dumps(args, ensure_ascii=False)})，" + (
                        "返回实况与未来 3 天预报。" if result.get("ok") else str(result.get("error", "执行失败"))
                    )
                else:
                    result = await call_tool(name, args, ctx.s)
                    desc = f"未知或不可用工具：{name}"

                tool_names.append(name)
                results.append({"tool_call_id": call_id, "name": name, "result": result})
                ok = bool(result.get("ok"))
                final_title = base_title + ("（失败）" if not ok else "")
                yield ("span", {"seq": seq_tool, "event": make_event(
                    seq_tool, node=node, kind="tool", loop=round_no,
                    title=final_title, desc=desc,
                    off=off_tool, dur=ctx.elapsed() - off_tool,
                    tool=label, channel=channel,
                    error=not ok, error_desc=None if ok else str(result.get("error", "")),
                    payload={
                        "input": input_payload,
                        "output": clip(json.dumps(result, ensure_ascii=False, indent=2)),
                    },
                    **emit_kwargs,
                )})
                messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": json.dumps(result, ensure_ascii=False),
                })

            yield ("span", {"seq": ctx.next_seq(), "event": make_event(
                ctx.seq, node="context", kind="context", loop=round_no,
                title=f"工具结果回填上下文 · {len(messages)} 条消息",
                desc=f"追加 {len(results)} 条 tool 结果，进入第 {round_no + 1} 圈推理。",
                off=ctx.elapsed(), dur=1, ctx=f"{len(messages)} 条消息",
                payload={
                    "input": {"role": "tool", "results": clip(json.dumps(results, ensure_ascii=False, indent=2))},
                    "output": f"上下文就绪：共 {len(messages)} 条消息，进入第 {round_no + 1} 圈推理。",
                },
                **emit_kwargs,
            )})
            continue

        answer = text
        yield ("span", {"seq": seq_llm, "event": llm_event(
            seq_llm, round_no, off_llm, ctx.elapsed() - off_llm,
            usage=usage, cost=cost, reasoning="".join(think_parts), answer=answer,
        )})
        # LLM Span 的 INPUT 已按请求时的 messages 生成，随后补写最终回答以闭合历史
        messages.append({"role": "assistant", "content": answer})
        off_ans = ctx.elapsed()
        yield ("span", {"seq": ctx.next_seq(), "event": make_event(
            ctx.seq, node="answer", kind="answer", loop=round_no,
            title=f"回答 · 已输出 {len(answer)} 字符",
            desc=(
                f"子 Agent {ctx.agent_name} 完成摘要，回传主 Agent。"
                if is_child
                else f"第 {ctx.turn} 轮对话结束，会话已保存 {ctx.turn} 轮历史（共 {len(messages)} 条消息）。"
            ),
            off=off_ans, dur=ctx.elapsed() - off_ans,
            payload={
                "input": f"大模型返回文本（{len(answer)} 字符）",
                "output": clip(answer) or "（空回答）",
            },
            **emit_kwargs,
        )})
        yield ("loop_result", {
            "messages": messages, "answer": answer, "usage": total_usage,
            "cost_cny": round(total_cost, 6), "model": model,
            "loops": round_no, "tools": tool_names,
        })
        return

    # 兜底：达到工具轮数上限仍未产出最终回答
    limit_msg = f"已达到最多 {max_rounds} 轮工具调用上限，请简化问题后重试。"
    yield ("loop_result", {
        "answer": "", "usage": total_usage, "cost_cny": round(total_cost, 6),
        "model": model, "loops": last_round, "tools": tool_names,
        "messages": messages, "error": limit_msg,
    })
    if not is_child:
        yield ("error", {"message": limit_msg})


async def run_agent(
    message: str,
    mcp: MCPManager | None = None,
    *,
    history: list[dict[str, Any]] | None = None,
    turn: int = 1,
    context_meta: dict[str, Any] | None = None,
    tone_id: str | None = None,
    memory_recall: dict[str, Any] | None = None,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """逐条 yield (sse_type, data)，SSE、非流式接口与 CLI 共用同一套轨迹。

    history 为只读历史快照；本轮消息在内部工作副本中演化，成功后通过 commit 事件交回调用方持久化。
    记忆召回块与语气预设只在请求工作副本前置注入 system，commit 前按前缀长度剥离，不写入持久化历史。
    子 Agent 上下文始终留在局部副本中，仅摘要经 delegate_task 的 tool 结果回填主历史。
    """
    started = time.perf_counter()
    s = get_settings()
    client = DeepSeekClient(s)
    mcp_tools = mcp.schemas if mcp else []
    all_schemas = [*TOOL_SCHEMAS, DELEGATE_SCHEMA, *mcp_tools]
    preset = resolve_tone(tone_id, s.default_tone_id)
    effective_tone = resolved_tone_id(tone_id, s.default_tone_id)
    memory_block = str((memory_recall or {}).get("memory_block") or "")
    recalled_items = list((memory_recall or {}).get("items") or [])
    system_part: list[dict[str, Any]] = (
        ([{"role": "system", "content": memory_block}] if memory_block else [])
        + ([{"role": "system", "content": preset.system}] if preset is not None else [])
    )
    system_prefix_len = len(system_part)
    base_history = list(history or [])
    messages: list[dict[str, Any]] = [*system_part, *base_history, {"role": "user", "content": message}]
    meta = {
        **(context_meta or {}),
        "tone_injected": preset is not None,
        "tone_id": effective_tone,
        "tone_label": preset.label if preset is not None else "",
        "memory_injected": bool(memory_block),
        "memory_count": len(recalled_items),
        "memory_ids": [it.get("id") for it in recalled_items if it.get("id")],
    }
    ctx = RunContext(s=s, client=client, mcp=mcp, started=started, turn=turn)

    loop_result: dict[str, Any] = {}
    async for kind, data in _execute_loop(
        ctx, messages, all_schemas, max_rounds=MAX_TOOL_ROUNDS,
        meta=meta, history_len=len(base_history), mcp_tools_len=len(mcp_tools),
        memory_recall=memory_recall,
    ):
        if kind == "loop_result":
            loop_result = data
        else:
            yield kind, data

    if loop_result.get("error"):
        # 主/子循环均以带 error 的 loop_result 交回错误汇总，不提交历史
        return

    main_usage = loop_result.get("usage") or {}
    usage = {
        "prompt_tokens": int(main_usage.get("prompt_tokens") or 0) + ctx.sub_usage["prompt_tokens"],
        "completion_tokens": int(main_usage.get("completion_tokens") or 0) + ctx.sub_usage["completion_tokens"],
    }
    if main_usage.get("prompt_cache_hit_tokens"):
        usage["prompt_cache_hit_tokens"] = int(main_usage["prompt_cache_hit_tokens"])
    cost = round(float(loop_result.get("cost_cny") or 0) + ctx.sub_cost, 6)
    answer = loop_result.get("answer") or ""
    tools = list(loop_result.get("tools") or [])
    persist_messages = list(loop_result["messages"][system_prefix_len:])
    yield ("commit", {
        "messages": persist_messages,
        "answer": answer, "usage": usage, "cost_cny": cost,
        "loops": loop_result["loops"], "tools": tools,
    })
    yield ("done", {
        "answer": answer, "usage": usage, "cost_cny": cost,
        "model": loop_result.get("model") or s.model,
        "loops": loop_result["loops"], "tools": tools, "turn": turn,
        "tone_id": effective_tone,
        "subagents": ctx.sub_calls,
    })
