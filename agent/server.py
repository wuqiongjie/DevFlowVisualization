"""FastAPI 服务：支持天气工具调用的单次对话 Agent + SSE 执行轨迹 + 静态页面托管。"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from .config import ROOT, get_settings
from .mcp_client import MCPManager
from .runner import run_agent
from .tools import TOOL_SCHEMAS

mcp_manager = MCPManager()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # MCP stdio 子进程在 lifespan 单任务内启动与销毁，所有请求共享常驻会话
    try:
        await mcp_manager.start()
    except Exception as exc:
        mcp_manager.startup_errors["manager"] = f"{type(exc).__name__}: {exc}"
    yield
    await mcp_manager.close()


app = FastAPI(title="Tool-Calling Agent", version="0.3.0", lifespan=lifespan)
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
        "tools": [item["function"]["name"] for item in TOOL_SCHEMAS] + mcp_manager.tool_names,
        "mcp": {
            "connected": [r["server_key"] for r in mcp_manager.init_reports],
            "tool_count": len(mcp_manager.tool_names),
            "errors": mcp_manager.startup_errors,
        },
    }


@app.post("/api/chat")
async def chat(req: ChatRequest) -> dict[str, Any]:
    """非流式单次对话：返回回答、用量、估算费用与完整事件轨迹。"""
    message = req.message.strip()
    if not message:
        return {"error": "消息不能为空"}

    spans: dict[int, dict[str, Any]] = {}
    answer_parts: list[str] = []
    usage: dict[str, Any] = {}
    cost = 0.0
    model = ""
    loops = 1
    tools: list[str] = []
    error = ""
    async for kind, data in run_agent(message, mcp=mcp_manager):
        if kind == "span":
            spans[data["seq"]] = data["event"]
        elif kind == "delta":
            answer_parts.append(data["content"])
        elif kind == "reset":
            answer_parts = []
        elif kind == "error":
            error = data.get("message", "调用失败")
        elif kind == "done":
            usage = data.get("usage") or {}
            cost = float(data.get("cost_cny") or 0)
            model = data.get("model", "")
            loops = int(data.get("loops") or 1)
            tools = list(data.get("tools") or [])

    result: dict[str, Any] = {
        "answer": "".join(answer_parts),
        "model": model,
        "usage": usage,
        "cost_cny": cost,
        "events": [spans[k] for k in sorted(spans)],
        "loops": loops,
        "tools": tools,
    }
    if error:
        result["error"] = error
    return result


@app.post("/api/chat/stream")
async def chat_stream(req: ChatRequest) -> StreamingResponse:
    """流式单次对话：SSE 推送 span / delta / reasoning / reset / done / error。"""
    message = req.message.strip()

    async def generator():
        async for kind, data in run_agent(message, mcp=mcp_manager):
            yield _sse(kind, data)

    return StreamingResponse(
        generator(),
        media_type="text/event-stream; charset=utf-8",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
