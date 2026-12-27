"""终端单次聊天：python -m agent "你的问题" """
from __future__ import annotations

import argparse
import asyncio

from .config import get_settings
from .deepseek import DeepSeekClient, DeepSeekError
from .trace import estimate_cost


async def main() -> None:
    parser = argparse.ArgumentParser(description="DeepSeek 单次聊天 Agent（无历史、无工具）")
    parser.add_argument("message", help="要发送的单条消息")
    args = parser.parse_args()

    s = get_settings()
    try:
        result = await DeepSeekClient(s).chat(args.message)
    except DeepSeekError as exc:
        print(f"[ERROR] {exc}")
        raise SystemExit(1) from None
    cost = estimate_cost(s, result["usage"])
    print(result["answer"])
    usage = result["usage"]
    print(
        f"\n--- model={result['model']} prompt={usage.get('prompt_tokens', 0)} "
        f"completion={usage.get('completion_tokens', 0)} cost≈¥{cost:.6f} ---"
    )


if __name__ == "__main__":
    asyncio.run(main())
