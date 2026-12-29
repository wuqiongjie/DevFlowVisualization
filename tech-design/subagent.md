# 子 Agent 接入方案（由简单到复杂）

> 状态：**L1 已实现**（详见 `tech-design/subagent-l1.md`），L2–L4 待定。基线为多轮对话 + 天气/MCP 工具调用版本，对应 `features.md` 与 `tech-design/multi-turn-chat.md`。本文做方案分级与技术可行性论证；L1 落地代码见 `agent/subagent.py`、`agent/runner.py`、`agent/trace.py` 与 `index.html`。

## 1. 目标与判定标准

### 1.1 目标

在保持「真实执行轨迹可视化」与现有 SSE 协议兼容的前提下，为当前单 Agent 系统引入子 Agent 能力，并在执行流水、时间线与 Span 详情中清晰呈现委派边界、子任务上下文与父子关系。

### 1.2 什么才算「子 Agent」

依据 `agent-concepts.md` §3.6，真正的 Subagent 需同时满足三项：

1. **独立上下文**：子任务拥有自己的 `messages` 工作副本，不继承主会话全量历史，执行结束后仅向主 Agent 回传摘要；
2. **独立角色约束**：拥有自己的系统提示、工具白名单与步数/预算上限；
3. **独立推理闭环**：能自主决定调用哪些工具、何时结束，而不是固定脚本。

只做工具别名或提示词模板包装的方案（下文 L0）不满足第 1、3 项，属于「伪子 Agent」，仅作为零风险过渡档列出。

### 1.3 当前代码的关键约束

| 位置 | 现状 | 对子 Agent 的约束 |
|---|---|---|
| `agent/runner.py:14/51/71` | `run_agent()` 单次生成 `(sse_type, data)`，`MAX_TOOL_ROUNDS=10`，`seq` 为函数内局部计数器 | 子 Agent 必须共享同一个 `seq` 与 `elapsed()` 时钟，否则前端按 `seq` upsert 会互相覆盖 |
| `agent/runner.py:236/242` | 流式 `delta` / `reasoning` 不带来源标识 | 子 Agent 的增量必须携带 `agentId`，否则会串入左侧主回复气泡 |
| `agent/runner.py:86/428/433` | `phase` 驱动左侧回执卡状态机；`done` 仅返回主循环最后一圈的 `usage/cost_cny` | 子 Agent 的 `phase` 需带 `agentId`；子调用的模型用量与费用必须并入 `done` 汇总 |
| `agent/trace.py:43` | `make_event()` 字段为 `seq/ts/off/dur/loop/node/kind/title/desc/span/payload/error/active/channel/ctx/tool` | 需以**可选字段**扩展 `agentId/parentSeq/depth`，保持旧事件零改动 |
| `agent/session.py` | 以单条 OpenAI `messages` 数组为唯一真源，`prepare/commit/rollback` 事务 | 子上下文不入库；子摘要作为主 Agent 的 `role=tool` 内容自然闭合 `tool_call_id` |
| `agent/mcp_client.py:55` | 常驻单例，两个 stdio `ClientSession` 被所有请求共享 | 并行子 Agent 对同一 MCP Server 的 `call_tool` 需评估并发安全，必要时按 server 加 `asyncio.Lock` |
| `index.html:561/720/1118/1184` | `NAMES/KIND_CODE` 固定类别、`phaseFromEvent()` 与 `handleSSE()` 假定单一执行主体 | 需增加子 Agent 徽章、按 `agentId` 过滤 `delta/phase`、流水缩进或前缀 |

**协议硬约束**：DeepSeek Chat Completions 兼容 OpenAI 格式，每条 `role=tool` 消息必须有前置 `assistant.tool_calls` 中匹配的 `tool_call_id`，且消息顺序不可打乱。子 Agent 只通过主 Agent 的 `delegate_task` 调用结果回填，天然满足该约束；不可把子 Agent 的 `messages` 直接拼接进主 `messages`。

## 2. 五档方案总览

| 档位 | 名称 | 核心机制 | 真子 Agent | 上下文隔离 | 并发 | 服务端改动 | 前端改动 | 主要风险 |
|---|---|---|---|---|---|---|---|---|
| **L0** | 角色化工具包装 | 在 `tools.py` 增加「专职工具」，复用现有调用链 | 否 | 无 | 无 | 极小（1 文件） | 零 | 名不副实，仅可视化标签收益 |
| **L1** | 同步串行委派 | `delegate_task(agent, task)` 工具化调用，复用 `run_agent` 引擎递归执行 | **是** | **有** | 串行 | 中（新增 1 文件 + runner 扩展） | 小（类别/徽章/来源过滤） | 延迟叠加；需防递归与费用漏算 |
| **L2** | 并行扇出 Fan-out | 主 Agent 一次派多个子任务，`asyncio.gather` 并发执行 | **是** | **有** | 并行 | 较大（事件总线 + 并发限额） | 中（父子关联、并行泳道） | 事件交错、MCP 会话并发安全、部分失败 |
| **L3** | 层级编排 / Handoff + Critic | Supervisor 状态机：计划 → 分发 → 汇总 → 复核 → 再规划 | **是** | **有** | 并行 + 动态 | 大（编排器 + 子任务账本） | 大（层级树/泳道、分账统计） | 成本与步数不可控、调试复杂 |
| **L4** | 跨进程 A2A | 子 Agent 作为远端 Agent Card，经 A2A 协议委派 | **是** | **强（跨进程）** | 分布式 | 很大（协议接入、鉴权、trace 传播） | 大（跨服务轨迹拼接） | 与本地单进程可视化定位不匹配 |

**推荐路线**：以 **L1 为首个落地档**（真子 Agent 的最小闭环，恰好补齐 `features.md` §8「Subagent 未实现」与 `agent-concepts.md` §3.6 概念映射），验证轨迹与计量后再叠加 **L2** 展示并行扇出；L3/L4 仅在出现跨轮任务编排或跨服务协作需求时考虑。

## 3. 逐档详细设计

### L0：角色化工具包装（伪子 Agent，零架构改动）

**机制**：不新增模型调用，把现有能力按「角色」封装为带角色描述的专用工具，例如 `specialist_weather_report(city)`、`specialist_project_brief(path)`，内部调用 `call_tool()` 或 `mcp.call_tool()` 后套用固定摘要模板返回。

**改动点**：
- `agent/tools.py`：增加 1–2 个包装工具及其 OpenAI function schema，并在 `TOOL_LABELS` / `TOOL_NODES` 注册（如 `tool:specialist`）。
- `agent/runner.py`：`all_schemas` 自动包含新工具，无需改动主循环。
- `index.html`：`NAMES` 增加 `'tool:specialist': '专职助手'`（可选，不改也能正常显示）。

**轨迹**：完全复用现有 `kind=tool` 双帧 Span（`active=true` → 终态覆盖），`phase: tool_call`，`payload.input/output` 为工具参数与模板摘要。

**评价**：零额外 token 成本、零前端风险，可在半小时内完成；但没有独立上下文与自主推理，不能作为「子 Agent」能力对外宣称。适合作为验证可视化标签体系的预热改动。

---

### L1：同步串行 `delegate_task`（真子 Agent 最小闭环）★ 推荐起点

**机制**：向主 Agent 暴露一个元工具 `delegate_task`，模型决定何时委派、委派给谁、传什么自包含任务描述。Runner 在执行该工具时创建一个受限的子 Agent 实例，子 Agent 在独立 `messages` 中跑自己的 ReAct 循环，最终只把摘要文本作为主 Agent 的 `role=tool` 结果回填。

**工具声明**（加入 `TOOL_SCHEMAS`）：

```json
{
  "type": "function",
  "function": {
    "name": "delegate_task",
    "description": "将子任务委派给专职子 Agent。子 Agent 在独立上下文中执行并仅回传摘要，适合信息收集、文档阅读、天气分析等可拆分任务。",
    "parameters": {
      "type": "object",
      "properties": {
        "agent": {"type": "string", "enum": ["doc_reader", "weather_analyst", "web_researcher"]},
        "task": {"type": "string", "description": "自包含的任务描述，不要依赖主对话上下文中的指代"}
      },
      "required": ["agent", "task"]
    }
  }
}
```

**核心新增文件 `agent/subagent.py`**：

```python
@dataclass(frozen=True)
class SubagentSpec:
    key: str                    # doc_reader / weather_analyst / web_researcher
    label: str                  # 中文展示名
    system: str                 # 独立系统提示
    tools: frozenset[str]       # 工具白名单（内置 + MCP 暴露名）
    max_rounds: int = 3         # 子循环上界
    max_summary_chars: int = 6000
```

三个初始角色建议：`doc_reader`（仅 `fs_*` 6 个只读工具）、`weather_analyst`（仅 `get_weather`）、`web_researcher`（仅 `fetch`）。上下文隔离与工具白名单同时成立，也是安全边界。

**`agent/runner.py` 改造**：
- 抽出共享执行上下文 `RunContext`，持有 `seq`、`last_off`、`started`、`emit`（事件产出函数）、`agent_id`、`depth`、`allowed_tools`、`budget`；主循环与子循环复用同一 `elapsed()` / `next_seq()`。
- 主循环的工具分支识别 `name == "delegate_task"`：先查 `SUBAGENTS[arguments["agent"]]`（非法角色直接返回 `ok=false`），再调用 `_run_subagent(...)`，把子摘要封装为 `{"ok": true, "agent": key, "summary": "...", "usage": ..., "cost_cny": ...}` 作为工具结果回填。
- 子循环构造 `[{"role": "system", "content": spec.system}, {"role": "user", "content": task}]`，`tools` 从 `all_schemas` 中按 `spec.tools` 过滤；复用 `DeepSeekClient.stream_chat()`，最多 `spec.max_rounds` 圈；子循环内遇到 `delegate_task` 直接拒绝（`depth >= 1`），杜绝无限递归。
- 子循环不推送 `("commit", ...)` 与 `("done", ...)`；其用量与费用累加到主循环的 `sub_usage` / `sub_cost`，在最终 `done` 中新增 `subagents` 明细，并令 `done.cost_cny = 主费用 + 子费用合计`、`usage` 为 token 累加值。

**事件与轨迹扩展**（`agent/trace.py` `make_event` 增加可选字段）：

| 字段 | 含义 | 主 Agent 事件 | 子 Agent 事件 |
|---|---|---|---|
| `agentId` | 执行主体标识 | 省略（或 `"root"`） | 如 `"sub-1-doc_reader"` |
| `parentSeq` | 委派边界 Span 的 seq | 省略 | 指向对应 `delegate_task` 的 seq |
| `depth` | 嵌套层级 | `0` | `1` |
| `agentName` | 角色展示名 | 省略 | 如 `"文档阅读员"` |

委派边界Span 采用现有双帧 upsert 语义：`kind="subagent"`、`node="agent:child"`、`tool=spec.key`、`active=true` 帧显示「正在委派 doc_reader…」，子执行结束后以相同 `seq` 推终态帧，`payload.input = {agent, task}`、`payload.output = {summary, usage, cost_cny, loops, tools}`。子内部事件仍使用 `llm / tool / context / answer` 原生 `kind`，因此时间线、Span 详情、IN/OUT 代码块与费用统计**无需重写**即可复用。

**前端改动（`index.html`）**：
1. `NAMES` 增加 `'agent:child': '子 Agent'`；`KIND_CODE` 增加 `'subagent': ['SUB', 'k-sub']`（沿用工业绿 `k-mem/k-skill` 色系或新增钢蓝色）。
2. `handleSSE()` 中 `delta` / `reasoning` / `phase` 若带 `agentId` 则**不写入主回复气泡与主卡状态机**（子 LLM 的 OUTPUT 仍由 `upsertLiveEvent` 按 seq 更新到对应 Span 详情）。
3. `renderFeed()` / `renderTimeline()` 对 `ev.agentId` 的事件增加前缀 `SUB·doc_reader` 或一级缩进；`renderDetail()` 增加「所属子 Agent / 委派序号」KV。
4. 回执卡底部 `ac-foot` 增加 `SUB <b>N</b>` 统计；`turnStats()` 纳入子 Agent 费用（因 `sumEventSpans` 已遍历全部 `ev.span`，只要子 LLM Span 带真实 `span` 即自动计入，需校验其与 `done.cost_cny` 一致）。

**评价**：改动集中在 1 个新文件 + `runner.py` + `trace.py` 少量字段 + 前端少量渲染分支；延迟为各子任务之和，但行为确定、易调试、事务与协议闭环完整。

---

### L2：并行扇出子 Agent（Fan-out）

**机制**：主 Agent 一次输出多个 `delegate_task` 调用（或显式 `fan_out(tasks=[...])` 工具），Runner 用 `asyncio.gather` 并发执行 2–N 个子 Agent，所有子事件按真实完成时间交错推送到同一条 SSE。

**相对 L1 的追加改动**：
- **事件产出改造**：`run_agent` 目前是层层 `yield` 的异步生成器，无法在多个协程中直接产出。两种实现路径：
  - *实时交错版（推荐）*：引入 `EventBus`（`asyncio.Queue` + 单一消费者），主/子协程统一 `await bus.emit(kind, data)`，SSE 层只消费队列，天然支持交错与单调递增 `off`。
  - *完成序回放版（简化）*：子协程把事件收集到列表，全部完成后按 `off` 排序回放。实现简单但丢失实时性，且并行感仅体现在时间线重叠上。
- **结果回填**：按 `tool_call_id` 一一对应收集全部子摘要，一次性追加多条 `role=tool` 消息，维持 OpenAI 协议闭环。
- **并发与资源上限**：`MAX_PARALLEL_SUBAGENTS = 3`（可配置）、单次请求子 Agent 总预算（token/费用/墙钟超时 `SUBAGENT_TIMEOUT`）、`asyncio.Semaphore` 限流。
- **MCP 并发安全**：`mcp_client.py` 的 `ClientSession` 是 stdio 常驻单例，需按 `server_key` 加 `asyncio.Lock` 串行化 `call_tool`，或验证 SDK 并发请求安全性后再放开。
- **部分失败策略**：单个子 Agent 超时/报错时返回 `{"ok": false, "error": ...}` 给主 Agent，其余子任务继续；主 Agent 基于部分结果决定重试或降级回答，不触发整轮回滚。

**前端追加改动**：执行流水按 `parentSeq` 聚合成「委派组」，子事件相对父事件缩进显示；时间线允许同组内并行条重叠（多条 `tl-bar` 的 `left/width` 由共享 `off` 计算，已天然支持重叠）；回执卡阶段标题显示「并行调用 N 个子 Agent」。

**评价**：最贴合「子 Agent 节省主窗口 + 并行扇出」的标准语义，可视化表现力最强；代价是事件总线重构、顺序确定性与失败隔离复杂度上升。

---

### L3：层级编排 / Handoff + Critic（Supervisor 状态机）

**机制**：引入独立的 Supervisor（编排器）负责计划分解、动态派发、结果汇总与复核；子 Agent 升级为拥有独立角色、工具集与停止条件的可交接执行体，支持 Agent 间 Handoff 与 Critic/Reflexion 质量回路。

**追加组件**：
- `agent/orchestrator.py`：状态机 `plan → dispatch → aggregate → critique → replan → finalize`，带全局步数/预算护栏与最大重规划次数；计划产物可以是结构化任务 DAG，而非一次性工具调用。
- Handoff 机制：`kind="handoff"` 事件记录 `from_agent → to_agent` 及移交摘要，子 Agent 可把不完整结论转交另一个专职 Agent 续办。
- `agent/session.py` 扩展：从「单 `messages` 数组」升级为「主对话 + 子任务账本（subtask ledger）」，记录每个子任务的角色、输入、摘要、状态与费用，支持跨轮引用与失败重试。
- 可视化升级：新增层级树 / 泳道视图、Handoff 连线、按 Agent 维度的 token 与 ¥ 费用分账、重规划回路标记。这已接近对 `index.html` 轨迹渲染层的局部重构。

**评价**：能力最完整，可覆盖 Plan-and-Execute、Reflection、Debate 等模式；但调用链长、成本与延迟波动大、可观测性设计复杂度高，除非明确需要演示多智能体协作范式，否则不建议作为首期目标。

---

### L4：跨进程 / A2A 分布式子 Agent（延伸档）

**机制**：子 Agent 不局限于本进程，而是作为符合 A2A（Agent2Agent）协议的远端服务注册，通过 Agent Card 发现能力、提交 Task 并接收状态流转（`submitted / working / input-required / completed / failed`）。

**追加要点**：Agent Card 与能力协商、跨进程 Task 生命周期与流式状态转发、服务间鉴权与沙箱隔离、OpenTelemetry `trace_id` 跨服务传播并把远端事件映射回本地统一 Span 模型（MCP 连工具、A2A 连 Agent，两者互补）。

**评价**：面向开放生态与异构框架协作，与当前「本地单进程 + 单文件前端 + 真实链路教学可视化」的定位存在明显跨度；仅当出现多服务部署诉求时再评估。

## 4. 统一事件模型扩展（跨 L1–L4 复用）

在 `agent/trace.py:make_event()` 中仅追加可选字段，保持向后兼容：

```python
agentId: str | None = None      # 执行主体；None 表示主 Agent
parentSeq: int | None = None    # 委派边界 Span 的 seq
depth: int = 0                  # 嵌套深度，L1 固定 0/1
agentName: str | None = None    # 角色中文名，供 UI 展示
```

配套路由规则（前端 `handleSSE`）：

| SSE 事件 | 带 `agentId` 时的处理 |
|---|---|
| `span` | 正常按 `seq` upsert；`agentId/parentSeq` 用于分组缩进与详情展示 |
| `phase` | 仅 `agentId` 为空时更新主回执卡状态；子 phase 可在子任务条展示 |
| `delta` | 仅 `agentId` 为空时追加到主回复气泡；子增量只落在其 LLM Span 的 `payload.output` |
| `reasoning` | 同上，仅更新对应子 LLM Span 的 `span.think` |
| `done` | 主 Agent 汇总 `subagents` 明细，费用与 token 合计需与 Span 汇总一致 |

## 5. 关键风险与规避

1. **seq 冲突**：子 Agent 绝不可使用独立的局部 `seq`；必须由共享 `RunContext.next_seq()` 分配。
2. **主回复串台**：子 Agent 的 `delta/reasoning` 必须打 `agentId` 并由前端过滤，否则左侧回执卡会出现子思考或子回答文本。
3. **OpenAI 协议闭环**：子摘要只能作为主 Agent `delegate_task` 的 `role=tool` 结果回填，禁止把子 `messages` 展平进主历史；主 `SessionStore.commit()` 语义不变。
4. **费用与 token 失真**：当前 `done.cost_cny` 只反映主循环最后一圈；子 Agent 费用必须显式累加，且需与前端 `sumEventSpans()`（遍历所有 `ev.span`）核对一致。
5. **递归与预算失控**：`depth` 上限固定为 1（L1/L2）、子 `max_rounds` 与子任务总预算可配置，子循环禁用 `delegate_task`。
6. **MCP 并发安全**：L2 起对共享 stdio `ClientSession` 按 server 串行化调用，避免 anyio cancel scope 或请求交错问题。
7. **文档同步**：落地后需同步更新 `features.md` §8「未实现边界」与 `agent-concepts.md` §4 映射表，把 Subagent /（L2 起）Fan-out /（L3 起）Handoff 标为已实现。

## 6. 验收用例（按档递进）

| 档位 | 验收输入与预期 |
|---|---|
| L0 | 输入「总结 README.md 启动方式」→ 主 Agent 调用 `specialist_project_brief`，轨迹仅新增一条 `tool:specialist` 双帧 Span |
| L1 | 输入「读取 README.md 前 60 行总结启动方式，再查北京天气」→ 主 Agent 串行调用 `delegate_task(doc_reader)` 与 `delegate_task(weather_analyst)`；轨迹含委派边界 + 子 LLM/工具 Span；主会话只显示最终回答；子上下文不入库；第二轮指代可正常延续；`done.cost_cny` 与前端 Span 汇总一致 |
| L2 | 同 L1 输入但一次并行派发 2–3 个子 Agent → 事件按 `agentId` 可分组且时间线重叠，总耗时接近最长子任务，单子任务失败不影响其余，并发与预算上限生效 |
| L3 | 输入「调研项目架构并给出改进建议」→ 出现计划、分发、复核与再规划事件，Handoff 与子任务账本可追溯 |
| L4 | 远端 Agent Card 被发现并完成任务，跨进程 trace 串接为同一条流水 |
