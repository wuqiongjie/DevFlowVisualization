"""终端单次对话：python -m agent "北京今天天气怎么样" """
from __future__ import annotations

import argparse
import asyncio

from .mcp_client import MCPManager
from .runner import run_agent


async def main() -> None:
    parser = argparse.ArgumentParser(description="DeepSeek 单次对话 Agent（支持天气与 MCP 工具调用）")
    parser.add_argument("message", help="要发送的单条消息")
    args = parser.parse_args()

    mcp = MCPManager()
    parts: list[str] = []
    meta: dict = {}
    try:
        await mcp.start()
        async for kind, data in run_agent(args.message, mcp=mcp):
            if kind == "delta":
                parts.append(data["content"])
            elif kind == "reset":
                parts = []
            elif kind == "span":
                ev = data["event"]
                if ev["kind"] == "tool" and not ev.get("active"):
                    print(f"[TOOL] {ev['tool']} · {ev['title']}")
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
        f"prompt={usage.get('prompt_tokens', 0)} "
        f"completion={usage.get('completion_tokens', 0)} "
        f"cost≈¥{float(meta.get('cost_cny') or 0):.6f} ---"
    )


if __name__ == "__main__":
    asyncio.run(main())
