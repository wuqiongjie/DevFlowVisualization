"""FastAPI 服务：单次聊天 Agent + 统一事件流（SSE）+ 静态页面托管。"""
from __future__ import annotations

import json
import time
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from .config import ROOT, get_settings
from .deepseek import DeepSeekClient, DeepSeekError
from .trace import build_llm_span, clip, estimate_cost, make_event, truncate

app = FastAPI(title="Single-Turn Agent", version="0.1.0")
# 本地开发工具：同时支持 http://127.0.0.1:8000 与直接双击打开 index.html（Origin: null）
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=20000)


def _sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _events_for_request(message: str) -> list[dict[str, Any]]:
    """构造单次聊天的固定骨架事件（user + context），附带真实输入/输出载荷。"""
    short = truncate(message)
    return [
        make_event(
            1, node="user", kind="user",
            title=f"用户提问 · {short}",
            desc="输入一条自然语言任务，启动单次聊天（无历史上下文、无工具调用）。",
            off=0, dur=1,
            payload={
                "input": clip(message),
                "output": f"已入队 1 条 user 消息（{len(message)} 字符）。",
            },
        ),
        make_event(
            2, node="context", kind="context",
            title="组装上下文 · 1 条 user 消息",
            desc="仅携带当前这一条用户消息，请求间不保留任何会话状态。",
            off=1, dur=1, ctx="1 条消息",
            payload={
                "input": {"messages": [{"role": "user", "content": clip(message)}]},
                "output": f"上下文就绪：1 条 user 消息，约 {len(message)} 字符；无历史、无记忆、无工具结果。",
            },
        ),
    ]


def _llm_payload(settings: Any, message: str, stream: bool) -> dict[str, Any]:
    """返回与 DeepSeekClient 实际发送一致的请求体，长文本做可视化截断。"""
    body = DeepSeekClient(settings).payload(message, stream=stream)
    body["messages"] = [
        {**item, "content": clip(item["content"])} for item in body["messages"]
    ]
    return body


def _llm_event(
    seq: int,
    settings: Any,
    *,
    message: str,
    off: float,
    dur: float,
    usage: dict[str, Any] | None = None,
    cost: float = 0.0,
    reasoning: str = "",
    answer: str = "",
    stream: bool = True,
    active: bool = False,
    error_desc: str | None = None,
) -> dict[str, Any]:
    title = (
        "大模型推理 #1 · 调用失败"
        if error_desc
        else ("大模型推理 #1 · 正在生成回答" if active else f"大模型推理 #1 · {settings.model}")
    )
    output = (
        error_desc
        or ("等待模型流式输出…" if active else (clip(answer) or "（模型未返回文本内容）"))
    )
    return make_event(
        seq, node="llm", kind="llm",
        title=title,
        desc=(
            error_desc
            or ("单次调用 DeepSeek Chat Completions，流式接收生成结果。"
                if active else "单次调用 DeepSeek Chat Completions 完成，已统计真实 token 用量。")
        ),
        off=off, dur=dur,
        span=build_llm_span(settings, usage=usage, cost=cost, reasoning=reasoning),
        payload={"input": _llm_payload(settings, message, stream), "output": output},
        error=bool(error_desc), error_desc=error_desc, active=active,
    )


def _answer_event(seq: int, off: float, answer: str) -> dict[str, Any]:
    return make_event(
        seq, node="answer", kind="answer",
        title=f"回答 · 已输出 {len(answer)} 字符",
        desc="单次聊天结束，本次请求未保留会话状态。",
        off=off, dur=1,
        payload={
            "input": f"大模型返回文本（{len(answer)} 字符）",
            "output": clip(answer) or "（空回答）",
        },
    )


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(ROOT / "index.html", media_type="text/html; charset=utf-8")


@app.get("/api/health")
async def health() -> dict[str, Any]:
    s = get_settings()
    return {
        "ok": True,
        "key_configured": bool(s.api_key),
        "model": s.model,
        "thinking": s.thinking,
        "base_url": s.base_url,
    }


@app.post("/api/chat")
async def chat(req: ChatRequest) -> dict[str, Any]:
    """非流式单次聊天：返回回答、用量、估算费用与完整事件轨迹。"""
    message = req.message.strip()
    if not message:
        return {"error": "消息不能为空"}
    s = get_settings()
    client = DeepSeekClient(s)
    events = _events_for_request(message)
    started = time.perf_counter()
    try:
        result = await client.chat(message)
    except DeepSeekError as exc:
        events.append(
            _llm_event(
                3, s, message=message, off=2,
                dur=(time.perf_counter() - started) * 1000,
                error_desc=str(exc), stream=False,
            )
        )
        return {"error": str(exc), "events": events}
    elapsed = (time.perf_counter() - started) * 1000
    usage = result["usage"]
    cost = estimate_cost(s, usage)
    events.append(
        _llm_event(
            3, s, message=message, off=2, dur=elapsed,
            usage=usage, cost=cost, reasoning=result["reasoning"],
            answer=result["answer"], stream=False,
        )
    )
    events.append(_answer_event(4, 2 + elapsed, result["answer"]))
    return {
        "answer": result["answer"],
        "model": result["model"],
        "usage": usage,
        "cost_cny": round(cost, 6),
        "events": events,
    }


@app.post("/api/chat/stream")
async def chat_stream(req: ChatRequest) -> StreamingResponse:
    """流式单次聊天：SSE 推送事件轨迹、思维链与回答增量。"""
    message = req.message.strip()

    async def generator():
        s = get_settings()
        client = DeepSeekClient(s)
        started = time.perf_counter()
        for ev in _events_for_request(message):
            yield _sse("span", {"seq": ev["seq"], "event": ev})
        yield _sse("span", {"seq": 3, "event": _llm_event(3, s, message=message, off=2, dur=1, active=True)})

        answer_parts: list[str] = []
        reasoning_parts: list[str] = []
        usage: dict[str, Any] = {}
        model = s.model
        try:
            async for item in client.stream_chat(message):
                if item["type"] == "delta":
                    answer_parts.append(item["content"])
                    yield _sse("delta", {"content": item["content"]})
                elif item["type"] == "reasoning":
                    reasoning_parts.append(item["content"])
                    yield _sse("reasoning", {"content": item["content"]})
                elif item["type"] == "usage":
                    usage = item["usage"]
                    model = item.get("model", s.model)
        except DeepSeekError as exc:
            elapsed = (time.perf_counter() - started) * 1000
            yield _sse("span", {"seq": 3, "event": _llm_event(3, s, message=message, off=2, dur=elapsed, error_desc=str(exc))})
            yield _sse("error", {"message": str(exc)})
            return

        elapsed = (time.perf_counter() - started) * 1000
        answer = "".join(answer_parts)
        reasoning = "".join(reasoning_parts)
        cost = estimate_cost(s, usage)
        final_llm = _llm_event(
            3, s, message=message, off=2, dur=elapsed,
            usage=usage, cost=cost, reasoning=reasoning, answer=answer,
        )
        final_llm["span"]["model"] = model
        yield _sse("span", {"seq": 3, "event": final_llm})
        yield _sse("span", {"seq": 4, "event": _answer_event(4, 2 + elapsed, answer)})
        yield _sse("done", {"answer": answer, "usage": usage, "cost_cny": round(cost, 6), "model": model})

    return StreamingResponse(
        generator(),
        media_type="text/event-stream; charset=utf-8",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
