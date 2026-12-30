"""FastAPI 服务：多轮对话 Agent + SSE 执行轨迹 + 静态页面托管。"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from .config import ROOT, get_settings
from .db_admin import router as db_admin_router
from .mcp_client import MCPManager
from .memory import MemoryManager, disabled_memory_health
from .presets import resolved_tone_id, tone_catalog
from .runner import run_agent
from .session import SessionStore
from .store import SQLiteStore
from .subagent import DELEGATE_TOOL_NAME, SUBAGENTS
from .tools import TOOL_SCHEMAS

mcp_manager = MCPManager()
_startup_settings = get_settings()
_db_path = ROOT / _startup_settings.session_db_path
_shared_store: SQLiteStore | None = (
    SQLiteStore(_db_path)
    if (_startup_settings.session_persistence or _startup_settings.memory_enabled)
    else None
)
session_store = SessionStore(
    db_path=None if _shared_store is not None else (
        _db_path if _startup_settings.session_persistence else None
    ),
    store=_shared_store,
    persist_sessions=_startup_settings.session_persistence,
)
memory_manager: MemoryManager | None = (
    MemoryManager(_shared_store, enabled=_startup_settings.memory_enabled)
    if _shared_store is not None else None
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # 共享 SQLiteStore 同时服务 L1（可选）与 L2；退出时先收敛后台抽取再统一关闭连接
    if _shared_store is not None:
        _shared_store.open()
    session_store.open(get_settings())
    # MCP stdio 子进程在 lifespan 单任务内启动与销毁，所有请求共享常驻会话
    try:
        await mcp_manager.start()
    except Exception as exc:
        mcp_manager.startup_errors["manager"] = f"{type(exc).__name__}: {exc}"
    try:
        yield
    finally:
        try:
            if memory_manager is not None:
                await memory_manager.drain(timeout=3.0)
        finally:
            await mcp_manager.close()
            session_store.close()  # 仅关闭自建连接，共享连接不在这里关
            if _shared_store is not None:
                _shared_store.close()


app = FastAPI(title="Tool-Calling Agent", version="0.4.0", lifespan=lifespan)
# 本地开发工具：同时支持 http://127.0.0.1:8000 与直接双击打开 index.html（Origin: null）
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=20000)
    session_id: str | None = None
    tone_id: str | None = None


class ResetRequest(BaseModel):
    session_id: str = Field(..., min_length=1)


class MemoryCreateRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=500)
    kind: str = "fact"
    pinned: bool = False


class MemoryUpdateRequest(BaseModel):
    pinned: bool | None = None
    content: str | None = Field(default=None, min_length=1, max_length=500)
    kind: str | None = None


def _sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _health_sessions() -> dict[str, Any]:
    return session_store.stats(get_settings())


async def _chat_events(
    message: str,
    session_id: str | None,
    tone_id: str | None = None,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """会话事务编排：读取历史快照 → 执行 Agent → 成功后提交，失败或断开回滚。"""
    s = get_settings()
    prepared = await session_store.prepare(session_id, message, s)
    sid = prepared.session.id
    agent_iter = None
    memory_mgr = memory_manager
    try:
        recall = None
        if memory_mgr is not None and memory_mgr.enabled:
            recall = memory_mgr.recall(
                message, top_k=s.memory_top_k, max_chars=s.memory_max_chars, settings=s
            )
        context_meta = {
            "history_turns": len(prepared.session.turns),
            "history_chars": prepared.history_chars,
            "trim_enabled": prepared.trim_enabled,
            "evicted_turns": prepared.evicted_turns,
            "truncated_tools": prepared.truncated_tools,
            "preview_evicted_turns": prepared.preview_evicted_turns,
            "preview_truncated_tools": prepared.preview_truncated_tools,
            "preview_chars": prepared.preview_chars,
        }
        # 显式 finally：在 SSE 客户端断开（GeneratorExit / CancelledError）时同样释放锁
        run_kwargs: dict[str, Any] = {}
        if recall is not None:
            run_kwargs["memory_recall"] = recall
        agent_iter = run_agent(
            message,
            mcp=mcp_manager,
            history=prepared.history,
            turn=prepared.turn,
            context_meta=context_meta,
            tone_id=tone_id,
            **run_kwargs,
        )
        async for kind, data in agent_iter:
            if kind == "commit":
                # 内部事件：不转发给 SSE，由 SessionStore 原子落库并释放锁
                await session_store.commit(
                    sid,
                    data["messages"],
                    user=message,
                    answer=data["answer"],
                    usage=data["usage"],
                    cost_cny=data["cost_cny"],
                    loops=data["loops"],
                    tools=data["tools"],
                    trim_start=prepared.trim_start,
                    kept_turns=prepared.kept_turns,
                )
                # commit 成功后异步抽取事实；快照参数不引用 Session 可变对象，不阻塞 done
                if memory_mgr is not None and memory_mgr.enabled and data["answer"].strip():
                    recent_turns = [(t.user, t.answer) for t in (prepared.kept_turns or [])[-2:]]
                    memory_mgr.schedule_extract(
                        session_id=sid,
                        turn=prepared.turn,
                        user=message,
                        answer=data["answer"],
                        recent_turns=recent_turns,
                        settings=s,
                    )
                continue
            if kind == "done":
                data = {
                    **data,
                    "session_id": sid,
                    "turn": prepared.turn,
                    "tone_id": resolved_tone_id(tone_id, s.default_tone_id),
                }
            yield kind, data
    finally:
        if agent_iter is not None:
            await agent_iter.aclose()
        if session_store._is_locked(sid):
            session_store.rollback(sid)


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(ROOT / "index.html", media_type="text/html; charset=utf-8")


@app.get("/db")
async def db_admin_page() -> FileResponse:
    """SQLite 内容管理页面：浏览表结构、增删改行、只读 SQL 与导出。"""
    return FileResponse(ROOT / "db-admin.html", media_type="text/html; charset=utf-8")


app.include_router(db_admin_router)


@app.get("/api/health")
async def health() -> dict[str, Any]:
    s = get_settings()
    return {
        "ok": True,
        "key_configured": bool(s.api_key),
        "model": s.model,
        "thinking": s.thinking,
        "base_url": s.base_url,
        "tools": [item["function"]["name"] for item in TOOL_SCHEMAS] + [DELEGATE_TOOL_NAME] + mcp_manager.tool_names,
        "subagents": list(SUBAGENTS.keys()),
        "tones": tone_catalog(),
        "default_tone_id": s.default_tone_id,
        "mcp": {
            "connected": [r["server_key"] for r in mcp_manager.init_reports],
            "tool_count": len(mcp_manager.tool_names),
            "errors": mcp_manager.startup_errors,
        },
        "sessions": _health_sessions(),
        "memory": (
            memory_manager.health_info(s)
            if memory_manager is not None
            else disabled_memory_health(ROOT / s.session_db_path)
        ),
    }


@app.post("/api/chat")
async def chat(req: ChatRequest) -> dict[str, Any]:
    """非流式多轮对话：返回回答、用量、估算费用、完整事件轨迹与会话标识。"""
    message = req.message.strip()
    if not message:
        return {"error": "消息不能为空"}

    spans: dict[int, dict[str, Any]] = {}
    answer_parts: list[str] = []
    usage: dict[str, Any] = {}
    cost = 0.0
    model = ""
    loops = 1
    turn = 1
    session_id = ""
    tools: list[str] = []
    subagents: list[dict[str, Any]] = []
    error = ""
    async for kind, data in _chat_events(message, req.session_id, req.tone_id):
        if kind == "span":
            spans[data["seq"]] = data["event"]
        elif kind == "delta":
            if not data.get("agentId"):
                answer_parts.append(data["content"])
        elif kind == "reset":
            if not data.get("agentId"):
                answer_parts = []
        elif kind == "error":
            error = data.get("message", "调用失败")
        elif kind == "done":
            usage = data.get("usage") or {}
            cost = float(data.get("cost_cny") or 0)
            model = data.get("model", "")
            loops = int(data.get("loops") or 1)
            turn = int(data.get("turn") or 1)
            session_id = data.get("session_id", "")
            tools = list(data.get("tools") or [])
            subagents = list(data.get("subagents") or [])

    result: dict[str, Any] = {
        "answer": "".join(answer_parts),
        "model": model,
        "usage": usage,
        "cost_cny": cost,
        "events": [spans[k] for k in sorted(spans)],
        "loops": loops,
        "turn": turn,
        "session_id": session_id,
        "tone_id": resolved_tone_id(req.tone_id, get_settings().default_tone_id),
        "tools": tools,
        "subagents": subagents,
    }
    if error:
        result["error"] = error
    return result


@app.post("/api/chat/stream")
async def chat_stream(req: ChatRequest) -> StreamingResponse:
    """流式多轮对话：SSE 推送 span / phase / delta / reasoning / reset / done / error。"""
    message = req.message.strip()

    async def generator():
        events = _chat_events(message, req.session_id, req.tone_id)
        try:
            async for kind, data in events:
                yield _sse(kind, data)
        finally:
            # 客户端断开时主动关闭内层事件流，确保会话锁与 HTTP 连接被释放
            await events.aclose()

    return StreamingResponse(
        generator(),
        media_type="text/event-stream; charset=utf-8",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/session/reset")
async def reset_session(req: ResetRequest) -> dict[str, Any]:
    """清空指定会话的上下文与轮次汇总；会话不存在时幂等成功。"""
    await session_store.reset(req.session_id)
    return {"ok": True, "session_id": req.session_id}


@app.get("/api/sessions")
async def list_sessions(limit: int = Query(50, ge=1, le=200)) -> dict[str, Any]:
    """按最近更新倒序返回会话摘要列表，供前端选择会话。"""
    s = get_settings()
    return {
        "sessions": session_store.list_summaries(s, limit=limit),
        **session_store.stats(s),
    }


@app.get("/api/sessions/{session_id}")
async def get_session(session_id: str) -> dict[str, Any]:
    """返回单会话逐轮展示记录，供切换会话时重建左侧对话卡片。"""
    detail = session_store.get_detail(session_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="会话不存在或已过期")
    return detail


def _require_memory_manager() -> MemoryManager:
    """记忆管理接口在 memory_manager 非空（L1 或 L2 任一开启）时开放，不看 enabled 开关。"""
    if memory_manager is None:
        raise HTTPException(
            status_code=503,
            detail="长期记忆存储未启用：请设置 MEMORY_ENABLED=enabled（或 SESSION_PERSISTENCE=enabled）并重启服务",
        )
    memory_manager._ensure_store()
    return memory_manager


@app.get("/api/memories")
async def list_memories(
    kind: str | None = None,
    q: str | None = None,
    limit: int = Query(100, ge=1, le=500),
) -> dict[str, Any]:
    mm = _require_memory_manager()
    s = get_settings()
    return {
        "memories": mm.list_memories(kind=kind, q=q, limit=limit),
        "stats": mm.stats(s),
    }


@app.post("/api/memories")
async def create_memory(req: MemoryCreateRequest) -> dict[str, Any]:
    mm = _require_memory_manager()
    s = get_settings()
    content = req.content.strip()
    if not content:
        raise HTTPException(status_code=422, detail="content 不能为空")
    return mm.create_memory(
        content=content, kind=req.kind, pinned=req.pinned, max_items=s.memory_max_items
    )


@app.patch("/api/memories/{mem_id}")
async def update_memory(mem_id: str, req: MemoryUpdateRequest) -> dict[str, Any]:
    mm = _require_memory_manager()
    content = req.content.strip() if req.content is not None else None
    if content == "":
        raise HTTPException(status_code=422, detail="content 不能为空")
    updated = mm.update_memory(mem_id, content=content, kind=req.kind, pinned=req.pinned)
    if updated is None:
        raise HTTPException(status_code=404, detail="记忆不存在")
    return updated


@app.delete("/api/memories/{mem_id}")
async def delete_memory(mem_id: str) -> dict[str, Any]:
    mm = _require_memory_manager()
    deleted = mm.delete_memory(mem_id)
    return {"ok": True, "id": mem_id, "deleted": deleted}
