"""单次对话 + 工具调用执行循环：统一产出 Span/Event 轨迹与回答增量。"""
from __future__ import annotations

import json
import time
from typing import Any, AsyncIterator

from .config import get_settings
from .deepseek import DeepSeekClient, DeepSeekError
from .tools import TOOL_LABELS, TOOL_NODES, TOOL_SCHEMAS, call_tool
from .trace import build_llm_span, clip, estimate_cost, make_event, truncate

MAX_TOOL_ROUNDS = 2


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
    client: DeepSeekClient, messages: list[dict[str, Any]], stream: bool
) -> dict[str, Any]:
    body = client.payload(messages, stream=stream, tools=TOOL_SCHEMAS)
    body["messages"] = _visible_messages(body["messages"])
    return body


async def run_agent(message: str) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """逐条 yield (sse_type, data)，SSE、非流式接口与 CLI 共用同一套轨迹。"""
    started = time.perf_counter()
    s = get_settings()
    client = DeepSeekClient(s)
    messages: list[dict[str, Any]] = [{"role": "user", "content": message}]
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
                "input": _llm_payload(client, messages, stream=True),
                "output": output,
            },
            error=bool(error_desc), error_desc=error_desc, active=active,
        )

    # 01 用户提问
    off0 = elapsed()
    yield ("span", {"seq": next_seq(), "event": make_event(
        seq, node="user", kind="user",
        title=f"用户提问 · {truncate(message)}",
        desc="输入一条自然语言任务，启动单次对话（携带天气查询工具）。",
        off=off0, dur=elapsed() - off0,
        payload={"input": clip(message), "output": f"已入队 1 条 user 消息（{len(message)} 字符）。"},
    )})

    # 02 上下文与工具清单
    off1 = elapsed()
    yield ("span", {"seq": next_seq(), "event": make_event(
        seq, node="context", kind="context",
        title="组装上下文 · 1 条 user 消息 + 1 个工具",
        desc="仅携带当前消息与工具声明（get_weather），请求间不保留会话状态。",
        off=off1, dur=elapsed() - off1, ctx="1 条消息",
        payload={
            "input": {"messages": _visible_messages(messages), "tools": TOOL_SCHEMAS},
            "output": "上下文就绪：1 条 user 消息，已注册 get_weather 天气查询工具；无历史、无记忆。",
        },
    )})

    answer = ""
    reasoning = ""
    usage: dict[str, Any] = {}
    model = s.model
    tool_names: list[str] = []
    last_round = 1

    for round_no in range(1, MAX_TOOL_ROUNDS + 2):
        last_round = round_no
        seq_llm = next_seq()
        off_llm = elapsed()
        yield ("span", {"seq": seq_llm, "event": llm_event(
            seq_llm, round_no, off_llm, 1, active=True,
        )})

        parts: list[str] = []
        think_parts: list[str] = []
        calls: list[dict[str, Any]] = []
        round_usage: dict[str, Any] = {}
        round_model = model
        try:
            async for item in client.stream_chat(messages, tools=TOOL_SCHEMAS):
                if item["type"] == "delta":
                    parts.append(item["content"])
                    yield ("delta", {"content": item["content"]})
                elif item["type"] == "reasoning":
                    think_parts.append(item["content"])
                    yield ("reasoning", {"content": item["content"]})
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
                off_tool = elapsed()
                result = await call_tool(name, arguments, s)
                results.append({"tool_call_id": call_id, "name": name, "result": result})
                city = arguments.get("city", "") if isinstance(arguments, dict) else ""
                ok = bool(result.get("ok"))
                yield ("span", {"seq": next_seq(), "event": make_event(
                    seq, node=TOOL_NODES.get(name, "tool:other"), kind="tool", loop=round_no,
                    title=f"天气查询 · {city or '参数缺失'}" + ("" if ok else "（失败）"),
                    desc=f"调用 {TOOL_LABELS.get(name, name)}({json.dumps(arguments, ensure_ascii=False)})，"
                         + ("返回实况与未来 3 天预报。" if ok else str(result.get("error", "执行失败"))),
                    off=off_tool, dur=elapsed() - off_tool,
                    tool=TOOL_LABELS.get(name, name),
                    error=not ok, error_desc=None if ok else str(result.get("error", "")),
                    payload={
                        "input": {"name": name, "arguments": arguments},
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
        off_ans = elapsed()
        yield ("span", {"seq": next_seq(), "event": make_event(
            seq, node="answer", kind="answer", loop=round_no,
            title=f"回答 · 已输出 {len(answer)} 字符",
            desc="单次对话结束，本次请求未保留会话状态。",
            off=off_ans, dur=elapsed() - off_ans,
            payload={
                "input": f"大模型返回文本（{len(answer)} 字符）",
                "output": clip(answer) or "（空回答）",
            },
        )})
        yield ("done", {
            "answer": answer, "usage": usage, "cost_cny": round(cost, 6),
            "model": model, "loops": round_no, "tools": tool_names,
        })
        return

    # 兜底：达到工具轮数上限仍未产出最终回答
    yield ("error", {"message": f"已达到最多 {MAX_TOOL_ROUNDS} 轮工具调用上限，请简化问题后重试。"})
