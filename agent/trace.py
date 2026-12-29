"""统一 Span/Event 轨迹模型：与前端 index.html 的事件字段保持一致。"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any

from .config import Settings

CN_TZ = timezone(timedelta(hours=8))


def now_iso() -> str:
    return datetime.now(CN_TZ).isoformat(timespec="milliseconds")


def _is_peak() -> bool:
    """北京时间周一至周五 9:00-12:00、14:00-18:00 为高峰时段。"""
    now = datetime.now(CN_TZ)
    return now.weekday() < 5 and (9 <= now.hour < 12 or 14 <= now.hour < 18)


def estimate_cost(settings: Settings, usage: dict[str, Any] | None) -> float:
    """按 DeepSeek 峰谷单价估算人民币费用（不含服务端联网等按次计费项）。"""
    usage = usage or {}
    prompt = int(usage.get("prompt_tokens") or 0)
    completion = int(usage.get("completion_tokens") or 0)
    details = usage.get("prompt_tokens_details") or {}
    cached = int(
        usage.get("prompt_cache_hit_tokens")
        or (details.get("cached_tokens") if isinstance(details, dict) else 0)
        or 0
    )
    cached = min(max(cached, 0), prompt)
    miss = prompt - cached
    peak = _is_peak()
    hit_rate = settings.price_hit_peak if peak else settings.price_hit_offpeak
    miss_rate = settings.price_miss_peak if peak else settings.price_miss_offpeak
    out_rate = settings.price_out_peak if peak else settings.price_out_offpeak
    return (cached * hit_rate + miss * miss_rate + completion * out_rate) / 1_000_000


def make_event(
    seq: int,
    *,
    node: str,
    kind: str,
    title: str,
    desc: str,
    off: float,
    dur: float,
    loop: int = 1,
    ctx: str | None = None,
    tool: str | None = None,
    span: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
    error: bool = False,
    error_desc: str | None = None,
    active: bool = False,
    channel: str | None = None,
    agentId: str | None = None,
    parentSeq: int | None = None,
    depth: int = 0,
    agentName: str | None = None,
) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "seq": seq,
        "ts": now_iso(),
        "loop": loop,
        "off": round(off),
        "dur": max(round(dur), 1),
        "node": node,
        "kind": kind,
        "title": title,
        "desc": desc,
    }
    if ctx is not None:
        ev["ctx"] = ctx
    if tool is not None:
        ev["tool"] = tool
    if span is not None:
        ev["span"] = span
    if payload is not None:
        ev["payload"] = payload
    if error:
        ev["error"] = True
    if error_desc:
        ev["errorDesc"] = error_desc
    if active:
        ev["active"] = True
    if channel is not None:
        ev["channel"] = channel
    if agentId is not None:
        ev["agentId"] = agentId
    if parentSeq is not None:
        ev["parentSeq"] = parentSeq
    if depth:
        ev["depth"] = depth
    if agentName is not None:
        ev["agentName"] = agentName
    return ev


def build_llm_span(
    settings: Settings,
    *,
    usage: dict[str, Any] | None = None,
    cost: float = 0.0,
    reasoning: str = "",
    agent_name: str | None = None,
) -> dict[str, Any]:
    usage = usage or {}
    think = reasoning.strip() or (
        "按模型决策调用可用工具或直接回答，流式接收生成结果。"
        if not settings.thinking
        else "思考模式已开启，等待思维链输出…"
    )
    if agent_name:
        think = f"子 Agent（{agent_name}）：{think}"
    return {
        "model": settings.model,
        "input": int(usage.get("prompt_tokens") or 0),
        "output": int(usage.get("completion_tokens") or 0),
        "cost": round(cost, 6),
        "file": "agent/deepseek.py",
        "think": clip(think, 4000),
    }


def truncate(text: str, limit: int = 40) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


def clip(text: str, limit: int = 8000) -> str:
    """保留可观察的原文，超长时标注原始长度，避免 SSE 载荷过大。"""
    text = str(text or "")
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… [已截断，原始共 {len(text)} 字符]"
