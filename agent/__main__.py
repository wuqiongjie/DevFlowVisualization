"""终端单次对话：python -m agent "北京今天天气怎么样" """
from __future__ import annotations

import argparse
import asyncio

from .mcp_client import MCPManager
from .presets import TONE_PRESETS
from .runner import run_agent


async def main() -> None:
    parser = argparse.ArgumentParser(description="DeepSeek 单次对话 Agent（支持天气、MCP 工具与子 Agent 委派）")
    parser.add_argument("message", help="要发送的单条消息")
    parser.add_argument("--tone", default=None, help="角色语气预设：" + " / ".join(TONE_PRESETS))
    args = parser.parse_args()

    mcp = MCPManager()
    parts: list[str] = []
    meta: dict = {}
    try:
        await mcp.start()
        async for kind, data in run_agent(args.message, mcp=mcp, tone_id=args.tone):
            if kind == "delta":
                if not data.get("agentId"):
                    parts.append(data["content"])
            elif kind == "reset":
                if not data.get("agentId"):
                    parts = []
            elif kind == "span":
                ev = data["event"]
                if ev["kind"] == "tool" and not ev.get("active"):
                    print(f"[TOOL] {ev['tool']} · {ev['title']}")
                elif ev["kind"] == "subagent" and not ev.get("active"):
                    print(f"[SUBAGENT] {ev.get('agentName') or ev.get('tool')} · {ev['title']}")
            elif kind == "done":
                meta = data
            elif kind == "error":
                print(f"\n[ERROR] {data['message']}")
                raise SystemExit(1)
    finally:
        await mcp.close()

    print("".join(parts))
    usage = meta.get("usage") or {}
    print(
        f"\n--- model={meta.get('model', '')} loops={meta.get('loops', 0)} "
        f"tools={','.join(meta.get('tools') or []) or '-'} "
        f"subagents={len(meta.get('subagents') or [])} "
        f"tone={meta.get('tone_id', 'default')} "
        f"prompt={usage.get('prompt_tokens', 0)} "
        f"completion={usage.get('completion_tokens', 0)} "
        f"cost≈¥{float(meta.get('cost_cny') or 0):.6f} ---"
    )


if __name__ == "__main__":
    asyncio.run(main())
