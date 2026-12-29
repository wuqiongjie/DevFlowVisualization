"""L1 子 Agent：角色注册表、工具白名单与同步串行委派执行器。

子 Agent 复用 runner._execute_loop 的同一套流式推理与工具调用逻辑，
仅在上下文、系统提示、工具白名单和循环上界上受限；执行结束后只把摘要回填主 Agent。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, AsyncIterator

from .trace import clip

if TYPE_CHECKING:
    from .runner import RunContext

DELEGATE_TOOL_NAME = "delegate_task"


@dataclass(frozen=True)
class SubagentSpec:
    key: str                     # 工具枚举值，如 doc_reader
    label: str                   # 中文展示名，如「文档阅读员」
    description: str             # 写入 delegate_task.agent 枚举描述
    system: str                  # 独立系统提示（约束只基于 task 回答、输出要点式摘要）
    tools: frozenset[str]        # 工具白名单：内置名 + MCP 暴露名
    max_rounds: int = 3          # 子循环上界（不超过主 MAX_TOOL_ROUNDS）
    max_summary_chars: int = 6000


SUBAGENTS: dict[str, SubagentSpec] = {
    "doc_reader": SubagentSpec(
        key="doc_reader",
        label="文档阅读员",
        description="只读文件分析：读取与检索项目文档，返回带路径与关键行的要点摘要",
        system=(
            "你是文档阅读员，只依据实际读取到的文件内容作答，禁止凭记忆推测。"
            "引用具体文件路径与关键行/段落，按要点式输出不超过 6000 字的中文摘要；"
            "若任务所需文件不存在或读取失败，明确说明失败原因，不要编造内容。"
        ),
        tools=frozenset({
            "fs_read_text_file", "fs_list_directory", "fs_directory_tree",
            "fs_search_files", "fs_get_file_info", "fs_list_allowed_directories",
        }),
        max_rounds=3,
    ),
    "weather_analyst": SubagentSpec(
        key="weather_analyst",
        label="天气分析员",
        description="天气查询与分析：查询指定城市实况及未来 3 天趋势并给出出行要点",
        system=(
            "你是天气分析员，只查询任务明确指定的城市，汇总实况与未来 3 天趋势，"
            "给出简要穿衣/出行建议。所有数值必须来自工具返回，不编造数据；"
            "输出不超过 6000 字的中文要点式摘要。"
        ),
        tools=frozenset({"get_weather"}),
        max_rounds=2,
    ),
    "web_researcher": SubagentSpec(
        key="web_researcher",
        label="网页研究员",
        description="网页抓取与事实提取：只抓取任务给出的 URL 并标注来源",
        system=(
            "你是网页研究员，只抓取任务中明确给出的 URL，提取与任务直接相关的事实并标注来源。"
            "不扩展到未指定站点，不编造抓取失败的内容；输出不超过 6000 字的中文要点式摘要。"
        ),
        tools=frozenset({"fetch"}),
        max_rounds=3,
    ),
}

DELEGATE_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": DELEGATE_TOOL_NAME,
        "description": (
            "将可独立完成的子任务委派给专职子 Agent。子 Agent 在独立上下文中运行，"
            "看不到主对话历史，只返回摘要；task 必须自包含，不要把「上文」「它」等指代写进 task。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "agent": {
                    "type": "string",
                    "enum": list(SUBAGENTS.keys()),
                    "description": "子 Agent 角色名：" + "；".join(
                        f"{spec.key}（{spec.label}：{spec.description}）"
                        for spec in SUBAGENTS.values()
                    ),
                },
                "task": {
                    "type": "string",
                    "description": "自包含的子任务描述，含完成该任务所需的全部文件名、城市名或 URL",
                },
            },
            "required": ["agent", "task"],
        },
    },
}


def filter_child_schemas(
    all_schemas: list[dict[str, Any]], spec: SubagentSpec
) -> tuple[list[dict[str, Any]], list[str]]:
    """按白名单过滤子 Agent 可见工具，并返回当前不可用的白名单工具名。"""
    available = {
        item.get("function", {}).get("name")
        for item in all_schemas
        if isinstance(item, dict)
    }
    child = [
        item for item in all_schemas
        if item.get("function", {}).get("name") in spec.tools
        and item.get("function", {}).get("name") != DELEGATE_TOOL_NAME
    ]
    return child, sorted(spec.tools - available)


async def _run_subagent(
    ctx: RunContext,
    *,
    agent_key: str,
    task: str,
    parent_seq: int,
    all_schemas: list[dict[str, Any]],
) -> AsyncIterator[tuple[str, Any]]:
    """串行执行一个子 Agent：逐条透传子事件，最终以内部 subagent_result 事件交回结果。"""
    spec = SUBAGENTS.get(agent_key)
    if spec is None:
        yield ("subagent_result", {
            "ok": False,
            "agent": agent_key,
            "error": f"未知子 Agent 角色：{agent_key}。可用角色：{', '.join(SUBAGENTS.keys())}",
        })
        return
    task = str(task or "").strip()
    if not task:
        yield ("subagent_result", {
            "ok": False, "agent": spec.key, "agentName": spec.label,
            "error": "子任务描述 task 不能为空",
        })
        return

    child_schemas, unavailable = filter_child_schemas(all_schemas, spec)
    system = spec.system
    if unavailable:
        system += "\n当前不可用工具：" + "、".join(unavailable) + "；请勿尝试调用这些工具。"

    agent_id = f"sub-{ctx.next_sub_id()}-{spec.key}"
    child_ctx = replace(
        ctx,
        agent_id=agent_id,
        agent_name=spec.label,
        parent_seq=parent_seq,
        depth=1,
    )
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": task},
    ]

    from .runner import _execute_loop

    loop_result: dict[str, Any] = {}
    async for kind, data in _execute_loop(
        child_ctx, messages, child_schemas, max_rounds=spec.max_rounds,
    ):
        if kind == "loop_result":
            loop_result = data
        elif kind == "error":
            loop_result = {"error": data.get("message", "子 Agent 执行失败")}
        else:
            yield kind, data

    child_usage = loop_result.get("usage") or {}
    child_cost = round(float(loop_result.get("cost_cny") or 0), 6)
    child_loops = int(loop_result.get("loops") or 1)
    child_tools = list(loop_result.get("tools") or [])
    child_error = loop_result.get("error")

    ctx.sub_usage["prompt_tokens"] += int(child_usage.get("prompt_tokens") or 0)
    ctx.sub_usage["completion_tokens"] += int(child_usage.get("completion_tokens") or 0)
    ctx.sub_cost += child_cost
    summary = clip(loop_result.get("answer") or "", spec.max_summary_chars)
    result: dict[str, Any] = {
        "ok": not bool(child_error),
        "agent": spec.key,
        "agentName": spec.label,
        "summary": summary,
        "usage": child_usage,
        "cost_cny": child_cost,
        "loops": child_loops,
        "tools": child_tools,
    }
    if child_error:
        result["error"] = str(child_error)
        result["summary"] = ""
    ctx.sub_calls.append({
        "agentId": agent_id,
        "agent": spec.key,
        "agentName": spec.label,
        "parentSeq": parent_seq,
        "ok": result["ok"],
        "summary": clip(summary, 240),
        "usage": child_usage,
        "cost_cny": child_cost,
        "loops": child_loops,
        "tools": child_tools,
    })
    yield ("subagent_result", result)
