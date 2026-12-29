"""多轮对话 + 工具调用执行循环：统一产出 Span/Event 轨迹与回答增量。"""
from __future__ import annotations

import json
import time
from typing import Any, AsyncIterator

from .config import get_settings
from .deepseek import DeepSeekClient, DeepSeekError
from .mcp_client import MCPManager
from .tools import TOOL_LABELS, TOOL_NODES, TOOL_SCHEMAS, call_tool
from .trace import build_llm_span, clip, estimate_cost, make_event, truncate

MAX_TOOL_ROUNDS = 10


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


async def run_agent(
    message: str,
    mcp: MCPManager | None = None,
    *,
    history: list[dict[str, Any]] | None = None,
    turn: int = 1,
    context_meta: dict[str, Any] | None = None,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """逐条 yield (sse_type, data)，SSE、非流式接口与 CLI 共用同一套轨迹。

    history 为只读历史快照；本轮消息在内部工作副本中演化，成功后通过 commit 事件交回调用方持久化。
    """
    started = time.perf_counter()
    s = get_settings()
    client = DeepSeekClient(s)
    mcp_tools = mcp.schemas if mcp else []
    all_schemas = [*TOOL_SCHEMAS, *mcp_tools]
    base_history = list(history or [])
    messages: list[dict[str, Any]] = [*base_history, {"role": "user", "content": message}]
    meta = context_meta or {}
    seq = 0
    last_off = -1.0

    def elapsed() -> float:
        """单调递增的毫秒时间轴，避免相邻事件在时间线上重叠。"""
        nonlocal last_off
        cur = (time.perf_counter() - started) * 1000
        last_off = max(cur, last_off + 1.0)
        return last_off

    def next_seq() -> int:
        nonlocal seq
        seq += 1
        return seq

    def emit_phase(phase: str, **data: Any) -> tuple[str, dict[str, Any]]:
        """统一注入对话轮次 turn；round 仍表示工具推理圈。"""
        return ("phase", {"phase": phase, "turn": turn, **data})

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
                    else f"大模型推理 #{round_no} · {s.model}"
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
            title=title, desc=desc, off=off, dur=dur,
            span=build_llm_span(s, usage=usage, cost=cost, reasoning=reasoning),
            payload={
                "input": _llm_payload(client, messages, stream=True, tools=all_schemas),
                "output": output,
            },
            error=bool(error_desc), error_desc=error_desc, active=active,
        )

    # 01 用户提问
    off0 = elapsed()
    yield ("span", {"seq": next_seq(), "event": make_event(
        seq, node="user", kind="user",
        title=f"用户提问 · {truncate(message)}",
        desc=f"输入一条自然语言任务，启动第 {turn} 轮对话（支持历史上下文与天气 / MCP 工具调用）。",
        off=off0, dur=elapsed() - off0,
        payload={"input": clip(message), "output": f"已入队 1 条 user 消息（{len(message)} 字符）。"},
    )})

    # 02 上下文与工具清单
    off1 = elapsed()
    history_turns = int(meta.get("history_turns") or 0)
    history_chars = int(meta.get("history_chars") or 0)
    trim_enabled = bool(meta.get("trim_enabled"))
    evicted_turns = int(meta.get("evicted_turns") or 0)
    truncated_tools = int(meta.get("truncated_tools") or 0)
    preview_evicted = int(meta.get("preview_evicted_turns") or 0)
    preview_truncated = int(meta.get("preview_truncated_tools") or 0)
    preview_chars = int(meta.get("preview_chars") or 0)
    if trim_enabled:
        trim_note = f"裁剪已启用：淘汰 {evicted_turns} 轮、截断 {truncated_tools} 条工具消息，保留 {history_chars} 字符。"
    else:
        trim_note = (
            f"裁剪未启用（SESSION_TRIM_ENABLED=disabled），保留全部 {history_chars} 字符；"
            f"裁剪预览：若启用将淘汰 {preview_evicted} 轮、截断 {preview_truncated} 条工具消息，"
            f"保留 {preview_chars} 字符。"
        )
    yield ("span", {"seq": next_seq(), "event": make_event(
        seq, node="context", kind="context",
        title=f"组装上下文 · {len(base_history)} 条历史 + 1 条 user 消息 + {len(all_schemas)} 个工具",
        desc=f"第 {turn} 轮对话：携带 {history_turns} 轮历史与工具声明（get_weather + {len(mcp_tools)} 个 MCP 工具），会话状态由 SessionStore 维护。",
        off=off1, dur=elapsed() - off1, ctx=f"{len(messages)} 条消息",
        payload={
            "input": {"messages": _visible_messages(messages), "tools": all_schemas},
            "output": (
                f"上下文就绪：{history_turns} 轮历史（{len(base_history)} 条消息）+ 当前 user，"
                f"共 {len(messages)} 条消息；已注册 get_weather 及 "
                f"{len(mcp_tools)} 个 MCP 工具（{', '.join(mcp.tool_names) if mcp else ''}）。{trim_note}"
            ),
        },
    )})

    # 03 MCP 握手与工具发现快照（来自服务启动阶段的 initialize + tools/list）
    if mcp is not None and (mcp.init_reports or mcp.startup_errors):
        off_m = elapsed()
        ok_names = [r["server_key"] for r in mcp.init_reports]
        yield ("span", {"seq": next_seq(), "event": make_event(
            seq, node="tool:mcp", kind="context",
            title=f"MCP 服务连接 · {len(ok_names)} 个已连接 / {len(mcp.tool_names)} 个工具可用",
            desc="通过 stdio 完成 MCP initialize 握手与 tools/list 发现；Filesystem 已按只读白名单过滤写工具。",
            off=off_m, dur=elapsed() - off_m, tool="MCP / initialize + tools/list",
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

    answer = ""
    reasoning = ""
    usage: dict[str, Any] = {}
    model = s.model
    tool_names: list[str] = []
    last_round = 1

    for round_no in range(1, MAX_TOOL_ROUNDS + 1):
        last_round = round_no
        seq_llm = next_seq()
        off_llm = elapsed()
        yield ("span", {"seq": seq_llm, "event": llm_event(
            seq_llm, round_no, off_llm, 1, active=True,
        )})
        yield emit_phase("thinking", round=round_no)

        parts: list[str] = []
        think_parts: list[str] = []
        calls: list[dict[str, Any]] = []
        round_usage: dict[str, Any] = {}
        round_model = model
        sent_reasoning_phase = False
        sent_delta_phase = False
        try:
            async for item in client.stream_chat(messages, tools=all_schemas):
                if item["type"] == "delta":
                    if not sent_delta_phase:
                        sent_delta_phase = True
                        yield emit_phase("generating", round=round_no)
                    parts.append(item["content"])
                    yield ("delta", {"content": item["content"]})
                elif item["type"] == "reasoning":
                    if not sent_reasoning_phase:
                        sent_reasoning_phase = True
                        yield emit_phase("reasoning", round=round_no)
                    think_parts.append(item["content"])
                    yield ("reasoning", {"content": item["content"]})
                elif item["type"] == "tool_planning":
                    yield emit_phase("tool_planning", round=round_no)
                elif item["type"] == "tool_calls":
                    calls = item["calls"]
                    round_usage = item.get("usage") or {}
                    round_model = item.get("model", model)
                elif item["type"] == "usage":
                    round_usage = item.get("usage") or {}
                    round_model = item.get("model", model)
        except DeepSeekError as exc:
            yield ("span", {"seq": seq_llm, "event": llm_event(
                seq_llm, round_no, off_llm, elapsed() - off_llm, error_desc=str(exc),
            )})
            yield ("error", {"message": str(exc)})
            return

        usage = round_usage or usage
        model = round_model
        text = "".join(parts)
        reasoning += "".join(think_parts)
        cost = estimate_cost(s, usage)

        if calls and round_no <= MAX_TOOL_ROUNDS:
            if text:
                # 工具决策轮若输出了前导文本， clears 会话气泡，避免与最终回答拼接
                yield ("reset", {})
            yield ("span", {"seq": seq_llm, "event": llm_event(
                seq_llm, round_no, off_llm, elapsed() - off_llm,
                usage=usage, cost=cost, reasoning="".join(think_parts), tool_calls=calls,
            )})
            yield ("span", {"seq": next_seq(), "event": make_event(
                seq, node="context", kind="context", loop=round_no,
                title=f"工具参数回填上下文 · {len(calls)} 次调用",
                desc="将模型的 assistant.tool_calls 追加到消息序列，准备执行工具。",
                off=elapsed(), dur=1, ctx=f"{len(messages) + 1} 条消息",
                payload={
                    "input": {"tool_calls": calls},
                    "output": f"已追加 1 条 assistant 消息，包含 {len(calls)} 个工具调用请求。",
                },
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
                tool_names.append(name)
                mcp_route = mcp.mcp_route(name) if mcp else None

                # 先确定展示元数据并推送 active Span 与 phase 信号，再真正执行工具，
                # 让前端在工具执行期间即可展示「调用 MCP / 调用工具」实时状态。
                if mcp_route is not None and mcp is not None:
                    server_key, mcp_tool = mcp_route
                    node = mcp.tool_nodes.get(name, "tool:mcp")
                    label = mcp.tool_labels.get(name, name)
                    arg_key = mcp.tool_arg_keys.get(name, "")
                    brief = str(arguments.get(arg_key) or "") if arg_key else ""
                    title_prefix = mcp.tool_titles.get(name, f"MCP {mcp_tool}")
                    base_title = f"{title_prefix} · {truncate(brief, 36)}" if brief else title_prefix
                    channel = "mcp"
                    active_desc = f"正在通过 stdio 向 {server_key} 发起 tools/call（{mcp_tool}），等待返回…"
                    input_payload: dict[str, Any] = {
                        "jsonrpc": "2.0", "method": "tools/call",
                        "params": {"name": mcp_tool, "arguments": arguments},
                    }
                    phase_data = {
                        "phase": "mcp_call", "round": round_no, "tool": name,
                        "server": server_key, "mcp_tool": mcp_tool, "label": label, "brief": brief,
                    }
                elif name == "get_weather":
                    node, label = TOOL_NODES[name], TOOL_LABELS[name]
                    city = arguments.get("city", "") if isinstance(arguments, dict) else ""
                    base_title = f"天气查询 · {city or '参数缺失'}"
                    brief = str(city or "")
                    channel = "builtin"
                    active_desc = f"正在调用 {label}（Open-Meteo 天气接口），等待返回…"
                    input_payload = {"name": name, "arguments": arguments}
                    phase_data = {
                        "phase": "tool_call", "round": round_no, "tool": name,
                        "label": label, "brief": brief, "arguments": arguments,
                    }
                else:
                    node, label = "tool:other", name
                    base_title = f"工具调用 · {name}"
                    brief = ""
                    channel = "builtin"
                    active_desc = f"正在调用工具 {name}…"
                    input_payload = {"name": name, "arguments": arguments}
                    phase_data = {
                        "phase": "tool_call", "round": round_no, "tool": name,
                        "label": label, "brief": brief, "arguments": arguments,
                    }

                seq_tool = next_seq()
                off_tool = elapsed()
                yield ("span", {"seq": seq_tool, "event": make_event(
                    seq_tool, node=node, kind="tool", loop=round_no,
                    title=base_title, desc=active_desc,
                    off=off_tool, dur=1, tool=label, channel=channel, active=True,
                    payload={"input": input_payload, "output": "工具执行中，等待返回结果…"},
                )})
                yield ("phase", {"turn": turn, **phase_data})

                if mcp_route is not None and mcp is not None:
                    server_key, mcp_tool = mcp_route
                    result = await mcp.call_tool(name, arguments)
                    desc = (
                        f"通过 stdio 向 {server_key} 发起 tools/call（{mcp_tool}），"
                        + ("执行成功。" if result.get("ok") else str(result.get("error", "执行失败")))
                    )
                elif name == "get_weather":
                    result = await call_tool(name, arguments, s)
                    desc = f"调用 {label}({json.dumps(arguments, ensure_ascii=False)})，" + (
                        "返回实况与未来 3 天预报。" if result.get("ok") else str(result.get("error", "执行失败"))
                    )
                else:
                    result = await call_tool(name, arguments, s)
                    desc = f"未知或不可用工具：{name}"

                results.append({"tool_call_id": call_id, "name": name, "result": result})
                ok = bool(result.get("ok"))
                final_title = base_title + ("（失败）" if not ok else "")
                yield ("span", {"seq": seq_tool, "event": make_event(
                    seq_tool, node=node, kind="tool", loop=round_no,
                    title=final_title, desc=desc,
                    off=off_tool, dur=elapsed() - off_tool,
                    tool=label, channel=channel,
                    error=not ok, error_desc=None if ok else str(result.get("error", "")),
                    payload={
                        "input": input_payload,
                        "output": clip(json.dumps(result, ensure_ascii=False, indent=2)),
                    },
                )})
                messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": json.dumps(result, ensure_ascii=False),
                })

            yield ("span", {"seq": next_seq(), "event": make_event(
                seq, node="context", kind="context", loop=round_no,
                title=f"工具结果回填上下文 · {len(messages)} 条消息",
                desc=f"追加 {len(results)} 条 tool 结果，进入第 {round_no + 1} 圈推理。",
                off=elapsed(), dur=1, ctx=f"{len(messages)} 条消息",
                payload={
                    "input": {"role": "tool", "results": clip(json.dumps(results, ensure_ascii=False, indent=2))},
                    "output": f"上下文就绪：共 {len(messages)} 条消息，进入第 {round_no + 1} 圈推理。",
                },
            )})
            continue

        answer = text
        yield ("span", {"seq": seq_llm, "event": llm_event(
            seq_llm, round_no, off_llm, elapsed() - off_llm,
            usage=usage, cost=cost, reasoning="".join(think_parts), answer=answer,
        )})
        # LLM Span 的 INPUT 已按请求时的 messages 生成，随后补写最终回答以闭合历史
        messages.append({"role": "assistant", "content": answer})
        off_ans = elapsed()
        yield ("span", {"seq": next_seq(), "event": make_event(
            seq, node="answer", kind="answer", loop=round_no,
            title=f"回答 · 已输出 {len(answer)} 字符",
            desc=f"第 {turn} 轮对话结束，会话已保存 {turn} 轮历史（共 {len(messages)} 条消息）。",
            off=off_ans, dur=elapsed() - off_ans,
            payload={
                "input": f"大模型返回文本（{len(answer)} 字符）",
                "output": clip(answer) or "（空回答）",
            },
        )})
        yield ("commit", {
            "messages": messages,
            "answer": answer, "usage": usage, "cost_cny": round(cost, 6),
            "loops": round_no, "tools": tool_names,
        })
        yield ("done", {
            "answer": answer, "usage": usage, "cost_cny": round(cost, 6),
            "model": model, "loops": round_no, "tools": tool_names, "turn": turn,
        })
        return

    # 兜底：达到工具轮数上限仍未产出最终回答
    yield ("error", {"message": f"已达到最多 {MAX_TOOL_ROUNDS} 轮工具调用上限，请简化问题后重试。"})
