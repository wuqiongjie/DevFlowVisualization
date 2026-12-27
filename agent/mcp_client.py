"""MCP 客户端管理器：通过 stdio 常驻连接 Filesystem（只读）与 Fetch 两个官方 MCP Server。"""
from __future__ import annotations

import os
import sys
import time
from contextlib import AsyncExitStack
from typing import Any

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client

from .config import ROOT

# Filesystem 只读白名单：明确排除 write_file / edit_file / move_file / create_directory 等写操作，
# 也不同时暴露语义重复的 read_file（统一用支持 head/tail 的 read_text_file）。
FS_READONLY_TOOLS: frozenset[str] = frozenset({
    "read_text_file",
    "list_directory",
    "directory_tree",
    "search_files",
    "get_file_info",
    "list_allowed_directories",
})

# server_key -> (暴露给模型的前缀, 前端 node, 展示标签)
_SERVER_PREFIX: dict[str, str] = {"filesystem": "fs_", "fetch": ""}
_SERVER_NODE: dict[str, str] = {"filesystem": "tool:fs", "fetch": "tool:fetch"}

# MCP 原始工具名 -> (事件标题前缀, 用于标题展示的关键参数名)
_TOOL_PRESENT: dict[str, tuple[str, str]] = {
    "read_text_file": ("MCP 文件读取", "path"),
    "list_directory": ("MCP 目录浏览", "path"),
    "directory_tree": ("MCP 目录树", "path"),
    "search_files": ("MCP 文件搜索", "pattern"),
    "get_file_info": ("MCP 文件信息", "path"),
    "list_allowed_directories": ("MCP 允许目录", ""),
    "fetch": ("MCP 网页抓取", "url"),
}

# 回填给大模型的单条工具文本上限，避免一次读取超大文件或网页撑爆上下文
MAX_RESULT_CHARS = 12000
CALL_TIMEOUT_SECONDS = 30.0


class MCPManager:
    """随应用生命周期常驻的单例：在启动阶段完成 initialize + tools/list，请求内只做 tools/call。

    注意：stdio_client 底层为 anyio cancel scope，start 与 close 必须在同一 Task 中调用
    （FastAPI lifespan 满足该约束；CLI 在单个 asyncio.run 协程内 try/finally 关闭）。
    """

    def __init__(self) -> None:
        self._stack: AsyncExitStack | None = None
        self._sessions: dict[str, ClientSession] = {}
        # 暴露给模型的工具名 -> (所属 server_key, MCP 原始工具名)
        self._routes: dict[str, tuple[str, str]] = {}
        self.schemas: list[dict[str, Any]] = []
        self.tool_nodes: dict[str, str] = {}
        self.tool_labels: dict[str, str] = {}
        self.tool_titles: dict[str, str] = {}
        self.tool_arg_keys: dict[str, str] = {}
        # 启动握手元数据与失败原因，供可视化 Span 和 /api/health 展示
        self.init_reports: list[dict[str, Any]] = []
        self.startup_errors: dict[str, str] = {}

    async def start(self) -> None:
        if self._stack is not None:
            return
        self._stack = AsyncExitStack()
        fs_dir = os.environ.get("MCP_FS_ALLOWED_DIR") or str(ROOT)
        specs: dict[str, tuple[StdioServerParameters, frozenset[str] | None]] = {
            "filesystem": (
                StdioServerParameters(
                    command="npx",
                    args=["-y", "@modelcontextprotocol/server-filesystem", fs_dir],
                ),
                FS_READONLY_TOOLS,
            ),
            "fetch": (
                StdioServerParameters(
                    command=sys.executable,
                    args=["-m", "mcp_server_fetch", "--ignore-robots-txt"],
                ),
                None,  # Fetch 仅有一个 fetch 工具，无白名单裁剪需求
            ),
        }

        for server_key, (params, allowlist) in specs.items():
            started = time.perf_counter()
            try:
                read, write = await self._stack.enter_async_context(stdio_client(params))
                session = await self._stack.enter_async_context(ClientSession(read, write))
                init = await session.initialize()
                listed = await session.list_tools()
            except Exception as exc:
                self.startup_errors[server_key] = f"{type(exc).__name__}: {exc}"
                continue

            self._sessions[server_key] = session
            prefix = _SERVER_PREFIX[server_key]
            exposed_names: list[str] = []
            filtered_out: list[str] = []
            for tool in listed.tools:
                if allowlist is not None and tool.name not in allowlist:
                    filtered_out.append(tool.name)
                    continue
                exposed_name = f"{prefix}{tool.name}"
                self._routes[exposed_name] = (server_key, tool.name)
                self.tool_nodes[exposed_name] = _SERVER_NODE[server_key]
                self.tool_labels[exposed_name] = f"mcp:{server_key} / {tool.name}"
                title_prefix, arg_key = _TOOL_PRESENT.get(tool.name, (f"MCP {tool.name}", "path"))
                self.tool_titles[exposed_name] = title_prefix
                self.tool_arg_keys[exposed_name] = arg_key
                self.schemas.append({
                    "type": "function",
                    "function": {
                        "name": exposed_name,
                        "description": f"[MCP {server_key}] {tool.description or tool.name}",
                        "parameters": tool.input_schema,
                    },
                })
                exposed_names.append(exposed_name)

            self.init_reports.append({
                "server_key": server_key,
                "command": [params.command, *params.args],
                "protocol_version": getattr(init, "protocol_version", ""),
                "server_name": init.server_info.name,
                "server_version": init.server_info.version,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                "exposed_tools": exposed_names,
                "filtered_tools": filtered_out,
            })

    async def close(self) -> None:
        if self._stack is not None:
            await self._stack.aclose()
        self._stack = None
        self._sessions.clear()
        self._routes.clear()
        self.schemas.clear()
        self.tool_nodes.clear()
        self.tool_labels.clear()
        self.tool_titles.clear()
        self.tool_arg_keys.clear()
        self.init_reports.clear()
        self.startup_errors.clear()

    @property
    def tool_names(self) -> list[str]:
        return list(self._routes.keys())

    def mcp_route(self, name: str) -> tuple[str, str] | None:
        return self._routes.get(name)

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """执行 MCP tools/call，返回与内置天气工具一致的 {"ok": ...} JSON 结构。"""
        route = self._routes.get(name)
        if route is None:
            return {"ok": False, "error": f"未知 MCP 工具：{name}"}
        server_key, mcp_tool = route
        session = self._sessions.get(server_key)
        if session is None:
            return {"ok": False, "error": f"MCP 服务 {server_key} 未连接"}

        try:
            result = await session.call_tool(
                mcp_tool, arguments, read_timeout_seconds=CALL_TIMEOUT_SECONDS
            )
        except Exception as exc:  # 含 MCP 协议错误、子进程异常退出或超时
            return {
                "ok": False, "server": server_key, "tool": mcp_tool,
                "error": f"{type(exc).__name__}: {exc}",
            }

        texts: list[str] = []
        extra: list[dict[str, Any]] = []
        for block in result.content:
            if isinstance(block, types.TextContent):
                texts.append(block.text)
            else:
                extra.append(block.model_dump(mode="json", by_alias=True, exclude_none=True))

        text = "\n".join(t for t in texts if t).strip()
        truncated = len(text) > MAX_RESULT_CHARS
        if truncated:
            text = text[:MAX_RESULT_CHARS] + f"\n… [已截断，原始共 {len(text)} 字符]"

        payload: dict[str, Any] = {
            "ok": not bool(result.is_error),
            "server": server_key,
            "tool": mcp_tool,
            "text": text,
        }
        if extra:
            payload["blocks"] = extra
        if result.structured_content is not None:
            payload["structured"] = result.structured_content
        if truncated:
            payload["truncated"] = True
        if result.is_error:
            payload["error"] = text or "MCP 工具返回 isError=true"
        return payload
