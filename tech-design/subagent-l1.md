# L1 子 Agent（同步串行委派）详细改动文档

> 状态：**已实现**（2026-12-29）。对应 `tech-design/subagent.md` 的 L1 档。在不重构事件总线、不改变 `SessionStore` 存储结构、不破坏现有 SSE 协议的前提下，落地「真子 Agent 最小闭环」：独立上下文 + 独立角色提示 + 工具白名单 + 摘要回填 + 父子轨迹可观测。

**落地偏差与补充说明**：
- `RunContext` 的 `seq / last_off / sub_seq` 收拢进引用共享的 `_Timeline`，避免 `dataclasses.replace()` 复制数值计数器导致父子 `seq` 碰撞（对应风险 1）。
- 主/子循环末尾以内部 `loop_result` 事件交回本层汇总；`_run_subagent` 以内部 `subagent_result` 交回工具结果，均不进入 SSE。
- 主循环全圈 token 与费用改为逐圈累计（原实现仅取最后一圈），使 `done.usage / cost_cny` 与前端 `sumEventSpans()` 一致。
- 子 `delta / reasoning / phase` 均带 `agentId`；子循环不推 `reset`，避免清空主回复气泡。

## 1. 范围与边界

### 1.1 本次实现

1. 主 Agent 可通过元工具 `delegate_task(agent, task)` 将子任务委派给专职子 Agent。
2. 初始注册 3 个角色：`doc_reader`（只读文件）、`weather_analyst`（天气分析）、`web_researcher`（网页抓取），各自拥有独立系统提示、工具白名单、最大推理圈数与摘要长度上限。
3. 子 Agent 复用同一套 `DeepSeekClient` 与 `run_agent` 执行引擎，共享全局 `seq` 与单调时间轴；执行结束后仅把摘要文本作为主 Agent 的 `role=tool` 结果回填。
4. 事件模型增加可选来源字段；前端可区分主/子事件，流水与时间线呈现父子关系，统计与费用与 Span 汇总一致。

### 1.2 明确不做（留给 L2+）

- 不做并行扇出（`asyncio.gather` / 事件总线），子任务严格串行；
- 不做子 Agent 再委派（`depth` 硬上限 1），不做 Handoff / Supervisor / Critic；
- 不持久化子 Agent 上下文，不扩展 `SessionStore` 的 `messages` 结构；
- 不接 A2A 或跨进程 Agent；
- 不新增子 Agent 专用持久化存储或鉴权体系。

### 1.3 基线核对（当前源码事实）

| 文件 | 关键位置 | 事实 |
|---|---|---|
| `agent/runner.py` | `MAX_TOOL_ROUNDS=10`（14）、`run_agent`（51）、`seq/last_off`（71–72）、`elapsed/next_seq/emit_phase/llm_event`（74–144）、工具分支（271–408）、`commit`（428）、`done`（433） | 单生成器逐条 `yield (sse_type, data)`；`seq` 为函数内局部变量；无 `system` 消息；`done.cost_cny` 仅取主循环最后一圈 |
| `agent/tools.py` | `TOOL_SCHEMAS`（28）、`TOOL_NODES/TOOL_LABELS`（49–50）、`TOOL_HANDLERS/call_tool`（147–159） | 内置仅 `get_weather`；`call_tool` 按名分发并返回 `{"ok": ...}` |
| `agent/mcp_client.py` | `schemas`（58）、`mcp_route()`、`call_tool()` | MCP 工具名集合可从 `mcp.schemas` 与 `mcp.tool_nodes` 获取 |
| `agent/trace.py` | `make_event`（43）、`build_llm_span`（92）、`clip`（120） | 事件字段固定集合；`build_llm_span.think` 默认文案仍写「单次对话模式」 |
| `agent/server.py` | `_chat_events`（62–111）、`chat`（138）、`chat_stream`（189） | 原样转发 `run_agent` 事件；`commit` 为内部事件；`/api/health.tools` 取 `TOOL_SCHEMAS + mcp_manager.tool_names` |
| `agent/session.py` | `prepare/commit/rollback` | 以完整 OpenAI `messages` 为唯一真源，要求 `tool_call_id` 闭环 |
| `index.html` | `NAMES/KIND_CODE`（561–572）、`turnStats`（832）、`renderChat`（846）、`renderFeed`（944）、`renderTimeline`（986）、`renderDetail`（1033）、`upsertLiveEvent`（1118）、`handleSSE`（1169） | 单一执行主体假设：`delta` 走 `lastLlm()` 写入 `state.liveAnswer`；`phase` 直接覆盖 `state.livePhase`；`recomputeStats()` 遍历 `ev.span` 累加 |

---

## 2. 总体架构

```text
run_agent(message, mcp, history, turn, context_meta)      # 签名不变，向后兼容
  └─ RunContext（共享 seq / elapsed / started / settings / client / mcp / turn）
       │
       ├─ _execute_loop(ctx, messages, schemas, opts)      # 主循环，depth=0
       │    │  识别 delegate_task 调用
       │    ├─ 推委派边界 Span（kind=subagent, active=true）+ phase: subagent_call
       │    ├─ _run_subagent(ctx, spec, task, parent_seq)  # 串行 await/async-for
       │    │    └─ _execute_loop(child_ctx, [system, user], filtered_schemas,
       │    │                      depth=1, max_rounds=spec.max_rounds)  # 复用同一引擎
       │    │         └─ yield 子事件（带 agentId/parentSeq/depth/agentName）
       │    ├─ 推委派边界终态 Span（同 seq 覆盖，output=摘要+子计量）
       │    └─ 追加 role=tool 消息（tool_call_id 对应 delegate_task）
       │
       ├─ yield ("commit", {...})   # 仅主 messages；子上下文不入库
       └─ yield ("done", {..., "subagents": [...], "cost_cny": 主+子, "usage": 主+子})
```

**关键取舍**：不另写 `SubagentRunner` 复制主循环，而是把现有 `for round_no in range(1, MAX_TOOL_ROUNDS + 1)` 抽成 `_execute_loop()`，主/子共用。这样修复工具循环、流式解析、错误归集时不会出现两套逻辑漂移；L1 串行执行时子生成器直接 `async for ev in _execute_loop(child_ctx, ...): yield ev`，无需引入队列。

---

## 3. 服务端改动清单

### 3.1 新增 `agent/subagent.py`（角色注册表与子 Agent 执行器）

**数据结构**：

```python
@dataclass(frozen=True)
class SubagentSpec:
    key: str                     # 工具枚举值，如 doc_reader
    label: str                   # 中文展示名，如「文档阅读员」
    description: str             # 写入 delegate_task.agent 枚举描述
    system: str                  # 独立系统提示（约束只基于 task 回答、输出要点式摘要）
    tools: frozenset[str]        # 工具白名单：内置名 + MCP 暴露名
    max_rounds: int = 3          # 子循环上界（不超过主 MAX_TOOL_ROUNDS）
    max_summary_chars: int = 6000
```

**初始角色定义**（建议，可在评审时调整）：

| key | label | 工具白名单 | max_rounds | 系统提示要点 |
|---|---|---|---|---|
| `doc_reader` | 文档阅读员 | `fs_read_text_file`, `fs_list_directory`, `fs_directory_tree`, `fs_search_files`, `fs_get_file_info`, `fs_list_allowed_directories` | 3 | 只依据读取到的文件内容作答；引用文件路径与关键行；输出不超过 6000 字的要点式摘要 |
| `weather_analyst` | 天气分析员 | `get_weather` | 2 | 只查询任务指定的城市，汇总实况与未来 3 天趋势，给出穿衣/出行要点，不编造数据 |
| `web_researcher` | 网页研究员 | `fetch` | 3 | 抓取任务给出的 URL，提取与任务直接相关的事实并标注来源，不扩展到未指定站点 |

**元工具声明**（加入 `TOOL_SCHEMAS`，仅主 Agent 可见；子 Agent 的工具列表按 `spec.tools` 过滤，天然不含 `delegate_task`）：

```python
DELEGATE_TOOL_NAME = "delegate_task"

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
                    "enum": ["doc_reader", "weather_analyst", "web_researcher"],
                    "description": "子 Agent 角色名",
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
```

**摘要策略**：直接使用子循环最终回答 `text` 经 `clip(text, spec.max_summary_chars)` 截断作为摘要，不再额外调用一次模型做摘要（避免每轮多一次 LLM 费用与延迟）。系统提示负责约束摘要格式。

**`_run_subagent()` 行为**：

1. 校验 `arguments["agent"]` 在 `SUBAGENTS` 中、`task` 非空；失败返回 `{"ok": False, "error": "..."}`，不进入子循环。
2. 校验 `spec.tools` 与当前 `all_schemas` 的交集；若某工具因 MCP 未连接而不可用，子 `schemas` 中不包含它，系统提示中可追加「不可用工具」说明。
3. 生成 `agent_id = f"sub-{ctx.next_sub_id()}-{spec.key}"`（每个主请求内从 1 递增，形如 `sub-1-doc_reader`）。
4. 构造子 `messages = [{"role": "system", "content": spec.system}, {"role": "user", "content": task}]`。
5. 以 `child_ctx = replace(ctx, agent_id=..., agent_name=spec.label, parent_seq=parent_seq, depth=1, ...)` 调用 `_execute_loop()` 并逐条向上 `yield`。
6. 子循环返回 `(summary, usage, cost_cny, loops, tools, error)`，汇总到 `ctx.sub_usage` / `ctx.sub_cost` / `ctx.sub_calls`。
7. 返回给主循环的结果对象：

```python
{
    "ok": True,
    "agent": spec.key,
    "agentName": spec.label,
    "summary": clip(summary, spec.max_summary_chars),
    "usage": child_usage,
    "cost_cny": round(child_cost, 6),
    "loops": child_loops,
    "tools": child_tools,
}
```

### 3.2 修改 `agent/runner.py`

| 位置 | 改动 |
|---|---|
| 顶部 | 引入 `from .subagent import DELEGATE_SCHEMA, DELEGATE_TOOL_NAME, SUBAGENTS, _run_subagent`，`from dataclasses import dataclass, field, replace` |
| `all_schemas`（67） | 改为 `[*TOOL_SCHEMAS, DELEGATE_SCHEMA, *mcp_tools]`；子 Agent 的 `schemas` 在 `_run_subagent` 内按 `spec.tools` 过滤 |
| `run_agent`（51） | 保持签名与公开行为不变；创建 `RunContext`，内部 `async for kind, data in _execute_loop(ctx, messages, all_schemas, ...): yield kind, data` |
| 前置 S1 上下文 Span（174–187） | 标题工具数按新 `all_schemas` 自动变化；`desc` 中补充「含 1 个委派元工具」；`payload.output` 列出可用子 Agent 角色（如 `doc_reader / weather_analyst / web_researcher`） |
| 主循环（219–437） | 抽取为 `_execute_loop(ctx, messages, schemas, *, system=None, max_rounds=None, ...)`；`emit_phase` 注入 `turn` 与 `agentId`（子事件带）；所有 `make_event` 带 `agentId/parentSeq/depth/agentName`（由 `ctx` 统一透传） |
| 工具分支（303–396） | 新增 `elif name == DELEGATE_TOOL_NAME:` 分支：先推委派边界 `active` Span 与 `phase: subagent_call`，再 `async for` 消费 `_run_subagent()` 的事件，最后用相同 `seq` 推终态 Span；工具结果对象即上节返回结构，按现有逻辑追加 `role=tool` 消息 |
| 错误分支（258–263） | 子循环内的 `DeepSeekError` 由 `_run_subagent` 捕获并转为 `{"ok": False, "error": str(exc)}` 回填主 Agent，不直接终止主请求；主循环自身错误语义不变 |
| `done`（433） | 新增 `subagents`: `ctx.sub_calls` 摘要列表；`usage` 为主 + 子 token 累加；`cost_cny` = `round(cost + ctx.sub_cost, 6)`；`tools` 保留主 Agent 工具名并附加 `delegate_task:doc_reader` 形式明细（便于 CLI 与统计） |
| `commit`（428） | 结构不变；`messages` 中 `delegate_task` 的 `role=tool` 结果已含摘要，主历史闭合成立 |

**RunContext 草案**：

```python
@dataclass
class RunContext:
    s: Settings
    client: DeepSeekClient
    mcp: MCPManager | None
    started: float
    last_off: float = -1.0
    seq: int = 0
    turn: int = 1
    agent_id: str | None = None       # None 表示主 Agent
    agent_name: str = ""
    parent_seq: int | None = None
    depth: int = 0
    sub_seq: int = 0                  # 子 Agent 编号，主请求内递增
    sub_calls: list[dict[str, Any]] = field(default_factory=list)
    sub_usage: dict[str, int] = field(default_factory=lambda: {
        "prompt_tokens": 0, "completion_tokens": 0,
    })
    sub_cost: float = 0.0

    def elapsed(self) -> float: ...   # 原 runner.elapsed 逻辑，全链共享
    def next_seq(self) -> int: ...    # 原 runner.next_seq 逻辑，全链共享
    def next_sub_id(self) -> int: ...
    def event_kwargs(self) -> dict[str, Any]:
        """返回 agentId/agentName/parentSeq/depth，主 Agent 时仅 depth=0。"""
```

**委派边界 Span 时序**（复用现有双帧 upsert）：

| 帧 | 字段 | 值 |
|---|---|---|
| active | `seq` | `seq_delegate`（由 `ctx.next_seq()` 分配） |
| | `kind` / `node` / `tool` | `subagent` / `agent:child` / `spec.label` |
| | `title` | `委派子 Agent · {spec.label} · {truncate(task, 36)}` |
| | `desc` | `正在独立上下文中执行 {spec.label}，仅回传摘要…` |
| | `phase` | `{"phase": "subagent_call", "turn": turn, "agent": spec.key, "agentName": spec.label, "task": truncate(task, 80)}` |
| | `payload` | `input = {"agent": spec.key, "task": task}`；`output = "子 Agent 执行中，等待摘要…"` |
| 终态 | `seq` | **同 `seq_delegate` 覆盖** |
| | `title` / `desc` | 成功：`委派子 Agent · {spec.label} · 已完成`；失败：`…（失败）` |
| | `error` / `errorDesc` | 子 Agent 失败时置位 |
| | `payload.output` | `{"ok": ..., "agent": ..., "summary": ..., "usage": ..., "cost_cny": ..., "loops": ..., "tools": ...}`（经 `clip()`） |

**子内部事件**（由 `_execute_loop` 子上下文产生）：`kind` 保持 `llm / context / tool / answer`；`agentId="sub-1-doc_reader"`、`agentName="文档阅读员"`、`parentSeq=seq_delegate`、`depth=1`；`loop` 为子循环内圈数（1..`spec.max_rounds`），`turn` 仍为当前对话轮次。子循环不推 `user` 与 `tool:mcp` 前置 Span（避免重复握手展示），从 `context` 或直接 `llm` 开始，建议在子循环起点推一个 `kind=context` 的子上下文 Span 展示 `[system, user] + 白名单工具`。

### 3.3 修改 `agent/trace.py`

`make_event()` 增加 4 个可选关键字参数，仅在非默认值时写入事件字典：

```python
agentId: str | None = None
parentSeq: int | None = None
depth: int = 0
agentName: str | None = None
```

`build_llm_span()` 增加可选 `agent_name: str | None = None`：
- 把默认 `think` 文案从过时的「单次对话模式：未启用思考链，由模型按决策调用天气 / MCP 工具或直接回答。」改为中性描述「按模型决策调用可用工具或直接回答，流式接收生成结果。」；
- `agent_name` 非空时在 `think` 前缀标注 `子 Agent（{agent_name}）：`，便于 Span 详情区分来源；`file` 字段仍为 `agent/deepseek.py`。

### 3.4 修改 `agent/tools.py`

- 把 `DELEGATE_SCHEMA` 追加到 `TOOL_SCHEMAS`（或由 `runner.py` 合并，二选一；建议由 `subagent.py` 导出、`runner.py` 合并，避免 `tools.py` 反向依赖 `subagent.py`）；
- `TOOL_LABELS` / `TOOL_NODES` 无需为 `delegate_task` 注册，因为委派分支不经过 `tool` 节点渲染；
- `call_tool()` 不变，`delegate_task` 在 `runner.py` 工具分支直接拦截，不进入 `TOOL_HANDLERS`。

### 3.5 修改 `agent/server.py` 与 `agent/config.py`（可选）

- `/api/health` 的 `tools` 列表由 `[item["function"]["name"] for item in TOOL_SCHEMAS] + mcp_manager.tool_names` 自动包含 `delegate_task`；建议额外返回 `subagents: list(SUBAGENTS.keys())`，便于调试与前端提示。无接口破坏性变更。
- **配置**：L1 不需要新增环境变量（角色参数在 `subagent.py` 常量中，便于评审与修改）。若希望可调，可在 `config.py` 增加 `SUBAGENT_MAX_ROUNDS=3`、`SUBAGENT_MAX_SUMMARY_CHARS=6000`、`SUBAGENT_ENABLED=enabled` 三项并同步 `.env.example`；**默认不引入**以保持改动面最小（待确认，见第 8 节）。

### 3.6 修改 `agent/__main__.py`

CLI 已消费 `delta / reset / span / done / error`，委派后会自动打印 `[TOOL]` 之外的子 Span 吗？当前只打印 `ev["kind"] == "tool"` 的终态帧。建议补充一行：

```python
elif ev["kind"] == "subagent" and not ev.get("active"):
    print(f"[SUBAGENT] {ev.get('agentName') or ev.get('tool')} · {ev['title']}")
```

并在末尾统计行追加 `subagents={len(meta.get('subagents') or [])}`，不改变原有输出格式。

---

## 4. 前端改动清单（`index.html`）

### 4.1 类别与样式（约 6 行）

- `NAMES`（561）：增加 `'agent:child': '子 Agent'`。
- `KIND_CODE`（568）：增加 `'subagent': ['SUB', 'k-sub']`。
- CSS（384–388 附近）：增加 `.feed-kind.k-sub { color: var(--success); border-color: var(--success); background: var(--success-soft); }`（沿用工业绿，符合 `design-contract.md` 色板约定，不新增主题变量）。
- CSS（418–422 附近）：增加 `.tl-bar.subagent { background: var(--success); }`。
- 可选：`state.filterNode` 点击按 `node` 筛选，子内部事件仍使用原 `node`，筛选行为无需改动。

### 4.2 增量事件路由（关键，防串台）

`handleSSE()`（1169）改 3 处：

1. `delta` 分支：定义 `lastLlm(agentId)`，按 `agentId` 匹配目标 LLM Span：
   - `msg.agentId` 为空 → 维持原逻辑，追加到 `state.liveAnswer` 与 `lastLlm(null)` 的 `payload.output`；
   - `msg.agentId` 非空 → **不写 `state.liveAnswer`、不渲染主回复气泡**，只把 `msg.content` 追加到最后一个 `ev.agentId === msg.agentId && ev.kind === 'llm'` 的 `payload.output`（若未找到则忽略），并仅在选中该 Span 时节流刷新详情。
2. `reasoning` 分支：同理按 `agentId` 定位子 LLM Span 更新 `span.think`；`msg.agentId` 非空时不写 `state.liveReasoning`、不展开主思考块。
3. `phase` 分支：`if (msg.agentId) return;`（忽略子 phase，主回执卡状态由主 Agent 的 `subagent_call` 驱动）；`resolveStatus().titles`（772–782）增加 `subagent_call: '委派子 Agent'`。

### 4.3 upsert 与渲染（约 15 行）

- `upsertLiveEvent()`（1118）：`if (ev.active && ev.kind === 'llm')` 分支增加 `!ev.agentId` 条件，避免子 LLM active 帧清空主 `state.liveReasoning`。
- `renderFeed()`（944）：`feed-meta` 末尾追加 `${ev.agentId ? ' · SUB ' + esc(ev.agentName || ev.agentId) : ''}`；可选对 `ev.depth > 0` 加 CSS 类 `.is-sub` 做 12px 左缩进（不改网格列数）。
- `renderTimeline()`（986）：`tl-name` 同理追加 `SUB` 前缀；`tl-bar` 的 `subagent` 类由现有 `ev.kind` 自动生效。
- `renderDetail()`（1033）：非 `span` 分支增加 `<span class="k">所属子 Agent</span><span class="v mono">${esc(ev.agentName || ev.agentId)} · 委派 #${ev.parentSeq}</span>`（仅 `ev.agentId` 存在时）；`span` 分支「圈数」文案对 `ev.agentId` 显示 `子循环 第 X / Y 圈`。
- `turnStats()`（832）：增加 `subCnt = events.filter(e => e && e.kind === 'subagent' && !e.active).length`；`agentCardHtml()`（806）的 `ac-foot`（821–827）增加 `<span>SUB <b>${stats.subCnt}</b></span>`。
- `SUGGESTIONS`（790）：新增一条子 Agent 预设，例如 `{ tag: 'SUBAGENT', cls: 't-tool', q: '让文档阅读员读取 README.md 前 60 行，总结启动方式' }`，便于直接验证。

**统计一致性**：`recomputeStats()`（609）与 `sumEventSpans()`（598）遍历全部事件的 `ev.span` 累加 token 与 ¥ 费用；子 LLM Span 带真实 `span` 后，底部控制条的 `TOKENS IN/OUT` 与 `COST ¥` 会自动包含子 Agent，与 `done.cost_cny` 对齐。

---

## 5. 事件与消息演化示例

**输入**：「读取 README.md 前 60 行总结启动方式，再查北京天气」

**典型 SSE 序列**（`seq` 示意，主/子共享计数器）：

| seq | 事件 | agentId | 说明 |
|---|---|---|---|
| 1 | `span` (`user`) | — | 用户提问 |
| 2 | `span` (`context`) | — | 上下文 + 9 个工具（天气 1 + MCP 7 + `delegate_task` 1） |
| 3 | `span` (`tool:mcp`) | — | MCP 握手快照（条件） |
| 4 | `span` (`llm`, active) → 终态 | — | 主第 1 圈：决策调用 `delegate_task(doc_reader)` |
| 5 | `span` (`context`) | — | 追加 `assistant.tool_calls` |
| 6 | `span` (`subagent`, active) + `phase: subagent_call` | — | 委派边界开始 |
| 7 | `span` (`context`) | `sub-1-doc_reader` | 子上下文：`[system, user] + 6 个 fs_*` |
| 8 | `span` (`llm`, active) → 终态 | `sub-1-doc_reader` | 子第 1 圈决策 `fs_read_text_file` |
| 9 | `span` (`tool`, active → 终态) | `sub-1-doc_reader` | 子调用 `fs_read_text_file` |
| 10 | `span` (`llm`, active) → 终态 | `sub-1-doc_reader` | 子第 2 圈产出摘要（仅子内部，不进主气泡） |
| 6 | `span` (`subagent`, 终态) | — | **同 seq 覆盖 6**，OUTPUT 为子摘要与子费用 |
| 11 | `span` (`context`) | — | 追加 `role=tool`（`tool_call_id` 对应 4） |
| 12 | `span` (`llm`, active) → 终态 | — | 主第 2 圈决策 `delegate_task(weather_analyst)` |
| … | … | `sub-2-weather_analyst` | 同上，串行 |
| N | `span` (`answer`) + `done` | — | 主最终回答；`done.subagents` 含 2 条明细，`cost_cny` 为主+子合计 |

**主 `messages` 演化**（严格闭合）：

```text
[user]
[user, assistant(tool_calls=[delegate_task#1])]
[user, assistant(tool_calls=[delegate_task#1]), tool(tool_call_id=#1, content=doc_reader 摘要 JSON)]
[user, assistant(tool_calls=[delegate_task#2]), tool(#1), assistant(tool_calls=[delegate_task#2]), tool(#2)]
[..., assistant(最终回答)]   # commit 落库
```

子 Agent 的 `[system, user, assistant(tool_calls), tool, assistant(摘要)]` 始终留在子局部工作副本中，不进入 `commit`；`SessionStore` 与按轮裁剪逻辑完全不受影响。

---

## 6. 测试计划

新增 `tests/test_subagent.py`（不调用真实 DeepSeek / MCP，沿用 `tests/test_chat_integration.py` 的 `_fake_stream` 模拟方式）：

| 用例 | 断言 |
|---|---|
| `test_delegate_schema_and_tool_whitelist` | 主 `all_schemas` 含 `delegate_task`；子 `client.stream_chat` 收到的 `tools` 仅为 `spec.tools` 过滤结果，且不含 `delegate_task`；子 `messages[0].role == "system"` |
| `test_child_context_isolation` | 主历史含前序对话时，子 `messages` 不含任何主历史消息，仅 `[system, user]` |
| `test_parent_and_child_share_seq_and_monotonic_off` | 全部 `span` 的 `seq` 严格连续且唯一；`off` 单调递增 |
| `test_delegate_boundary_double_frame` | 委派 `seq` 先 `active=true` 后终态覆盖；终态 `payload.output` 含子摘要与费用；子事件 `parentSeq == seq_delegate`、`depth == 1`、`agentId` 非空 |
| `test_commit_closes_tool_call_chain` | `commit.messages` 中每条 `role=tool` 都有前置匹配 `tool_call_id`；子 `messages` 未混入 |
| `test_cost_and_usage_aggregation` | `done.cost_cny == 主费用 + 子费用`；`done.usage` 为主+子 token 之和；`done.subagents` 长度等于委派次数；与 `sum(ev.span.cost)` 一致 |
| `test_invalid_agent_and_child_error` | 未知 `agent` 返回 `{"ok": False}`，不产子事件；子 `DeepSeekError` 转为委派终态 `error=True` 且主 Agent 可继续回答 |
| `test_no_recursion` | 子循环内模型再输出 `delegate_task` 时，返回未知工具错误，不产生二级子 Agent |

回归：`python -m unittest discover -s tests -v`，现有 19 项须全通过；前端 `node --check` 抽取脚本校验 + DOM 桩 SSE 模拟验证主气泡不出现子 `delta`、子 Span 详情可见。

---

## 7. 文档同步清单（实现后）

| 文件 | 更新内容 |
|---|---|
| `README.md` | 概述补充子 Agent；新增「子 Agent 委派」小节（角色表、工具白名单、`delegate_task` 示例）；`/api/health` 说明增加 `subagents`；目录结构增加 `agent/subagent.py` |
| `features.md` | 新增子 Agent 章节；§8 未实现边界中把 `Subagent` 改为已实现，Fan-out / Handoff / A2A 仍标未实现 |
| `agent-concepts.md` | §4 映射表补充「子智能体 / 上下文隔离 → `agent/subagent.py` + `delegate_task`」 |
| `tech-design/subagent.md` | 顶部标注 L1 已实现，L2–L4 待定 |
| `tech-design/subagent-l1.md` | 状态改为「已实现」，并附实测轨迹摘要 |

---

## 8. 待确认的设计决策（评审项）

1. **子摘要来源**：当前方案直接取子循环最终回答（`clip` 至 6000 字），不额外调用模型做摘要。**备选**：增加一次结构化摘要调用（更稳定但每轮多一次 LLM 费用）。
2. **角色与白名单**：初始 3 个角色（`doc_reader / weather_analyst / web_researcher`）及其工具集是否符合预期？是否需要增加「代码/配置分析员」等角色？
3. **配置开关**：是否需要在 `.env` 暴露 `SUBAGENT_ENABLED` / `SUBAGENT_MAX_ROUNDS` / `SUBAGENT_MAX_SUMMARY_CHARS`？当前默认全部内置常量，改动面最小。
4. **前端子事件呈现**：建议用「`SUB·角色名` 前缀 + 工业绿徽章」轻量表达父子关系，不做缩进树或泳道（留给 L2）。是否接受？
5. **工具轮数上限**：主循环 `MAX_TOOL_ROUNDS=10` 保持不变，子循环按角色 2–3 圈；委派一次子 Agent 计为主循环 1 圈。是否需要在 `done` 中单独返回 `total_llm_calls`（主+子）以更准确反映模型调用次数？

---

## 9. 验收标准

- [ ] 输入「读取 README.md 前 60 行总结启动方式，再查北京天气」时，主 Agent 能自主调用 `delegate_task(doc_reader)` 与 `delegate_task(weather_analyst)`，并给出整合后的最终回答。
- [ ] 执行流水与时间线可见委派边界 `SUB` 双帧与子 Agent 的 LLM/工具事件，均带 `SUB·角色名` 标识；Span 详情可查看子任务 INPUT/OUTPUT 与费用。
- [ ] 左侧会话窗只显示用户的提问与 Agent 最终回答，不出现子 Agent 的思考过程或中间摘要。
- [ ] 底部 `TOKENS IN/OUT`、`COST ¥` 与 `done.cost_cny`、各 Span `span.cost` 汇总一致。
- [ ] 第二轮提问（含指代）可正常续接；子上下文未污染主 `SessionStore.messages`。
- [ ] 子 Agent 不可用工具、未知角色、子模型报错时，主 Agent 均收到 `ok=false` 并降级回答，不导致整轮崩溃或历史污染。
- [ ] `python -m unittest discover -s tests -v` 全通过，现有 SSE 事件类型与字段保持向后兼容。
