"""前端子 Agent SSE 路由回归：用真实后端轨迹驱动 DOM 桩验证主气泡隔离。"""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent.config import ROOT
from agent.runner import run_agent
from agent.subagent import DELEGATE_TOOL_NAME
from tests.test_subagent import FakeMCP, _call, _fake_stream_factory


class FrontendSubagentSSETests(unittest.IsolatedAsyncioTestCase):
    async def test_child_delta_isolated_and_child_detail_visible(self):
        steps = [
            {"tool_calls": [_call(
                DELEGATE_TOOL_NAME,
                {"agent": "doc_reader", "task": "读取 README.md 前 60 行总结启动方式"},
                "c1",
            )]},
            {"answer": "子内部摘要", "reasoning": "子思考", "delta_parts": ["子内部", "摘要"]},
            {"answer": "主最终回答", "delta_parts": ["主最终", "回答"]},
        ]
        blocks: list[str] = []
        with patch("agent.runner.DeepSeekClient.stream_chat", _fake_stream_factory(steps)):
            async for kind, data in run_agent("读取 README.md 前 60 行总结启动方式", mcp=FakeMCP()):
                blocks.append(f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n")
        sse = "".join(blocks)

        # 二进制写入，避免 Windows 文本模式把 SSE 分隔符 \n\n 转成 \r\n\r\n
        with tempfile.NamedTemporaryFile("wb", suffix=".sse", delete=False) as fp:
            fp.write(sse.encode("utf-8"))
            path = Path(fp.name)
        try:
            proc = subprocess.run(
                ["node", str(Path(__file__).parent / "frontend_subagent_check.mjs"), str(path)],
                cwd=str(ROOT), capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("frontend subagent SSE checks passed", proc.stdout)
        finally:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
