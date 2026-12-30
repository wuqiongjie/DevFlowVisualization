# Runner 执行循环流程（`agent/runner.py`）

> 本文按当前源码核对：`agent/runner.py`（683 行）、`agent/subagent.py`（209 行）、`agent/server.py`（221 行）；行号以本次同步时的源码为准。描述对象为**多轮会话 + L1 子 Agent 委派**后的实现，主 / 子 Agent 共用同一个 `_execute_loop()`。

## 1. 入口与共享上下文

```python
async def run_agent(
    message: str,
    mcp: MCPManager | None = None,
    *,
    history: list[dict[str, Any]] | None = None,
    turn: int = 1,
    context_meta: dict[str, Any] | None = None,
) -> AsyncIterator[tuple[str, dict[str, Any]]]
```

`run_agent` 是异步生成器，逐条 `yield (sse_type, data)`；SSE、非流式接口与 CLI 共用同一套事件流。`history` 为只读快照，本轮消息在内部工作副本中演化，成功后通过内部 `commit` 事件交回调用方持久化。

初始化阶段（`:640-648`）：

| 变量 | 初值 / 来源 | 作用 |
|---|---|---|
| `started` | `time.perf_counter()` | 时间轴起点，供 `elapsed()` 计算相对毫秒偏移 |
| `s` / `client` | `get_settings()` / `DeepSeekClient(s)` | 配置与模型客户端 |
| `mcp_tools` / `all_schemas` | `mcp.schemas` / `[*TOOL_SCHEMAS, DELEGATE_SCHEMA, *mcp_tools]` | 内置 `get_weather` + 委派元工具 `delegate_task` + MCP 工具声明 |
| `messages` | `[*base_history, {"role": "user", "content": message}]` | 本轮工作副本，含历史快照与当前提问 |
| `ctx` | `RunContext(...)` | 承载共享 `_Timeline`、`turn` 与父子血缘字段 |

`_Timeline`（`:20-26`）与 `RunContext`（`:29-91`）是主 / 子 Agent 共享时序的关键：

- `seq`：全局唯一事件序号，前端按 `seq` 对 Span 做 upsert；主 / 子通过引用共享同一 `_Timeline`，避免 `replace()` 造成序号碰撞。
- `elapsed()`：`last_off = max(cur, last_off + 1.0)`，保证相邻事件在时间线上至少相差 1ms，避免重叠。
- `sub_seq` / `next_sub_id()`：生成 `sub-N-<key>` 形式的 `agentId`。
- `event_kwargs()`：仅 `depth > 0` 时输出 `agentId / parentSeq / depth / agentName`；`emit_phase()` 统一注入 `turn`，子事件额外带 `agentId`。
- `llm_event(...)`（`:143-201`）：统一构造 LLM Span，标题与描述随 `active / tool_calls / error_desc` 变化；`payload.input` 每次由 `_llm_payload()` 基于当前 `messages` 快照重建（`_visible_messages()` 逐项 `clip()` 至 8000 字符）。

## 2. 全流程总览

```mermaid
flowchart TD
    A["run_agent(message, mcp, history, turn)<br/>Settings · client · schemas · messages · RunContext"] --> B{"_execute_loop: is_child?"}
    B -- 否 --> C1["user Span → context Span → tool:mcp Span（条件）"]
    B -- 是 --> C2["独立 context Span<br/>system + user · 工具白名单 · loop=1"]
    C1 --> D["主循环 round_no = 1 .. max_rounds<br/>主 10 圈 / 子 2~3 圈"]
    C2 --> D
    D --> E["active LLM Span(seq_llm) + phase:thinking"]
    E --> F["client.stream_chat(messages, tools=schemas)"]
    F -->|"delta / reasoning / tool_planning / tool_calls / usage"| G["推送 delta / reasoning / phase<br/>记录当圈 usage 与 model"]
    F --> H{"DeepSeekError?"}
    H -- 是 --> I["错误 LLM Span（同 seq_llm）<br/>主/子: loop_result(error) · 主另推 error → return"]
    H -- 否 --> J{"calls 非空?"}
    J -- 否 --> K["终态 LLM Span(answer) → 补 assistant 消息<br/>→ answer Span → loop_result → return"]
    J -- 是 --> L["工具决策提交<br/>主: 可选 reset · 终态 LLM Span · context(assistant.tool_calls)"]
    L --> M{"逐条 call 路由"}
    M -- "delegate_task 且主 Agent" --> N["agent:child 双帧 Span + phase:subagent_call<br/>_run_subagent → 递归 _execute_loop"]
    M -- "MCP 工具" --> O["tool 双帧 Span + phase:mcp_call<br/>mcp.call_tool · JSON-RPC tools/call"]
    M -- "get_weather / 其他" --> P["tool 双帧 Span + phase:tool_call<br/>call_tool()"]
    N --> Q["追加 role=tool 消息"]
    O --> Q
    P --> Q
    Q --> R["context Span：工具结果回填 → continue 下一圈"]
    R --> D
    D -->|"循环自然结束"| S["上限兜底<br/>主/子: loop_result(error) · 主另推 error"]
    K --> T["run_agent 收尾"]
    S --> T
    T --> U{"loop_result.error?"}
    U -- 是 --> V["return，不提交历史"]
    U -- 否 --> W["合并主+子 usage / cost_cny<br/>yield commit → yield done"]
```

## 3. 前置阶段（`:203-294`）

| 身份 | 推送 Span | 要点 |
|---|---|---|
| 主 Agent | `user`（`seq=1`） | 原始提问入队与字符数确认 |
| 主 Agent | `context` | `history_len` 条历史 + 1 条 user + `len(schemas)` 个工具；`meta` 中的裁剪开关、淘汰轮数与裁剪预览写入说明 |
| 主 Agent（条件） | `tool:mcp` | 仅当 `mcp is not None and (mcp.init_reports or mcp.startup_errors)`；反映服务启动阶段 `initialize + tools/list` 缓存快照，本阶段**不新建连接** |
| 子 Agent | `context`（`loop=1`） | 仅 `[system, user]` 两条消息与角色工具白名单，不继承主会话历史；标题注明委派 `parent_seq` |

## 4. 主循环详解（`:305-625`）

上界为 `for round_no in range(1, max_rounds + 1)`：主 Agent 默认 `MAX_TOOL_ROUNDS = 10`（`:16`），子 Agent 取 `spec.max_rounds`（`doc_reader / web_researcher = 3`，`weather_analyst = 2`）。`round_no` 是**工具推理圈**，同一轮用户提问内可有多圈，与对话轮次 `turn` 不同。

### 4.1 发起推理与消费流式响应（L1–L2）

先以同一 `seq_llm` 推送 `active=True` 的 LLM Span（「正在决策」）与 `phase:thinking`，再调用 `ctx.client.stream_chat(messages, tools=schemas)`。内部 `item.type` 映射：

| `item.type` | 对外事件 / phase | 副作用 |
|---|---|---|
| `delta` | 首次 `phase:generating`，随后 `delta` | 追加 `parts`；带 `agentId` 时子回复独立隔离 |
| `reasoning` | 首次 `phase:reasoning`，随后 `reasoning` | 追加 `think_parts` |
| `tool_planning` | `phase:tool_planning` | 标记工具规划阶段 |
| `tool_calls` | 不直接推送 | 写入 `calls`、`round_usage`、`round_model` |
| `usage` | 不直接推送 | 写入 `round_usage`、`round_model` |

### 4.2 异常分支（L3，`:344-355`）

捕获 `DeepSeekError` 后，以同一 `seq_llm` 覆盖为 `error=True` 的 LLM Span，并交回带 `error` 的 `loop_result`；主 Agent 额外推送 `("error", {"message": ...})` 后返回，子 Agent 的 `error` 由 `_run_subagent` 包装为 `ok=False` 的委派结果。

### 4.3 计量累计（`:357-368`）

`usage = round_usage or usage`、`model = round_model`，当圈 `cost = estimate_cost(s, usage)`；`total_cost` 与 `total_usage`（`prompt_tokens` / `completion_tokens` / `prompt_cache_hit_tokens`，兼容 `prompt_tokens_details.cached_tokens`）**跨圈累加**，`reasoning` 亦跨圈累加，单个 LLM Span 的 `span.think` 仅展示当圈 `think_parts`。

### 4.4 工具决策分支（L4，`:370-584`）

循环内 `calls and round_no <= max_rounds` 等价于 `calls` 非空。执行顺序：

1. **前导文本清理**：工具决策轮若输出 `text` 且非子 Agent，推 `reset` 清空前端回复气泡，避免与最终回答拼接。
2. **终态 LLM Span**：同 `seq_llm` 覆盖 active 帧，携带 usage、cost、reasoning 与 `tool_calls` 决策 JSON；`payload.input` 仍为追加 `assistant` 前的 `messages` 快照。
3. **参数回填**：推 `context` Span，追加 `{"role": "assistant", "content": text or None, "tool_calls": [...]}`。
4. **逐条执行 `call`**：
   - **L1 委派边界**（`:408-475`）：`name == DELEGATE_TOOL_NAME and not is_child` 时，先推 `agent:child` / `kind=subagent` 的 `active=True` Span 与 `phase:subagent_call`；角色未知或 `task` 为空时直接构造失败结果，否则由 `_run_subagent()`（`subagent.py:118`）按白名单过滤 schema、构造独立 `[system, user]` 上下文，并递归调用 `_execute_loop(child_ctx, ..., max_rounds=spec.max_rounds)`，子事件逐条透传。最后以**相同 `seq_delegate`** 覆盖终态 Span（含摘要、子用量、子费用、圈数与工具），追加 `role=tool` 消息后 `continue`，不再走普通工具路由。
   - **普通工具路由**（`:477-571`）：优先级 ① `mcp.mcp_route(name)` → `node` 由 `tool_nodes` 映射、`channel="mcp"`、INPUT 为标准 JSON-RPC `tools/call`、`phase:mcp_call`、执行 `mcp.call_tool()`；② `get_weather` → `node=tool:weather`、`channel="builtin"`、`phase:tool_call`、执行 `call_tool()`；③ 其他 → `node=tool:other`，同样调用 `call_tool()` 返回「未知或不可用工具」。
   - **双帧 upsert**：每个 `call` 先推 `active=True` 的 `tool` Span 与对应 `phase`，真正执行后再以**相同 `seq_tool`** 推终态 Span（附 `error` 与结果 JSON），并追加 `{"role": "tool", "tool_call_id", "content"}`。
5. **结果回填**：推 `context` Span 说明追加 `len(results)` 条 tool 结果，`continue` 进入下一圈。

### 4.5 最终回答分支（L5，`:586-614`）

`calls` 为空时：以 `seq_llm` 推终态 LLM Span（`payload.output` 为回答原文）→ `messages.append({"role": "assistant", "content": answer})` 闭合历史 → 推 `answer` Span → `yield ("loop_result", {...})` 并 `return`。

### 4.6 轮数上限兜底（L6，`:616-625`）

`max_rounds` 圈全部返回工具调用时，循环自然退出：主 / 子 Agent 均交回带 `error` 的 `loop_result`；主 Agent 另推 `("error", {"message": "已达到最多 10 轮工具调用上限，请简化问题后重试。"})`，子 Agent 的 `error` 由 `_run_subagent` 包装为 `ok=False` 的委派结果，**不终止主循环**。

## 5. 收尾与会话提交（`:649-683`）

`run_agent` 捕获内部 `loop_result` 后：

- `loop_result.get("error")` 为真时直接返回，不提交历史，`_chat_events` 的 `finally` 回滚会话锁。
- 否则合并主循环用量与 `ctx.sub_usage`、`ctx.sub_cost`，得到含子 Agent 的合计 `usage / cost_cny`，依次 `yield ("commit", {messages, answer, usage, cost_cny, loops, tools})` 与 `yield ("done", {..., "subagents": ctx.sub_calls, "turn": turn})`。
- `commit` 是内部事件，由 `server.py:_chat_events` 消费并调用 `session_store.commit()` 原子落库，不转发给 SSE。

## 6. 事件与 Span 时序

一次含「委派子 Agent + 工具调用」的典型序列（`seq` 由 `next_seq()` 全局单调分配）：

| 序 | SSE 事件 | `seq` 行为 | 说明 |
|---|---|---|---|
| 1 | `span` (`user` / `context` / `tool:mcp`) | 新建 | 前置快照，仅主 Agent |
| 2 | `span` (`llm`, `active=true`) + `phase:thinking` | 新建 `seq_llm` | 第 1 圈推理开始 |
| 3 | `phase:generating` / `reasoning` / `tool_planning` + `delta` / `reasoning` | — | 流式增量；子 `delta` 带 `agentId` |
| 4 | `span` (`llm`, 终态) | **覆盖 2** | 工具调用决策 |
| 5 | `span` (`context`) | 新建 | 追加 `assistant.tool_calls` |
| 6 | `span` (`subagent`, `active=true`) + `phase:subagent_call` | 新建 `seq_delegate` | 委派边界开始 |
| 7 | 子 Agent 的 `span` / `phase` / `delta` / `reasoning` | 共享全局 `seq` | 携带 `agentId / parentSeq / depth / agentName`；子 `phase` 不覆盖主卡片状态 |
| 8 | `span` (`subagent`, 终态) | **覆盖 6** | 子摘要、用量、费用、圈数 |
| 9 | `span` (`tool`, `active=true`) + `phase:mcp_call` / `tool_call` | 新建 `seq_tool` | 工具执行开始 |
| 10 | `span` (`tool`, 终态) | **覆盖 9** | 工具执行结果 |
| 11 | `span` (`context`) | 新建 | 工具结果回填，`continue` 下一圈 |
| 12 | `span` (`llm`, 终态) + `span` (`answer`) | **覆盖当圈 `seq_llm`** | 最终回答闭合 |
| 13 | `done` | — | 汇总 `answer / usage / cost_cny / model / loops / tools / subagents / turn` |

`reset` 仅出现在工具决策轮带前导文本时；`error` 出现在主 Agent 的 `DeepSeekError` 或轮数上限时。

## 7. 下游消费方式

| 入口 | 文件 | 消费方式 |
|---|---|---|
| 会话编排 | `agent/server.py:63` `_chat_events` | `session_store.prepare()` → `run_agent()` → 拦截 `commit` 落库；`finally` 关闭生成器并回滚未提交锁 |
| SSE 流式 | `agent/server.py:196` `chat_stream` | 转发除 `commit` 外全部事件；`done` 注入 `session_id` |
| 非流式 | `agent/server.py:140` `chat` | `span` 按 `seq` 存字典排序输出；仅主 Agent 的 `delta` / `reset` 拼装 `answer`；`done` 提取计量字段与 `subagents` |
| CLI | `agent/__main__.py` | 仅主 `delta` 拼正文、`reset` 清空；工具 / 子 Agent 终态 Span 打印 `[TOOL]` / `[SUBAGENT]`；`done` 打印统计与 `¥` 费用 |

## 8. 与旧基线版的差异及实现备注

本次同步替代了改造前 402 行基线版的描述，主要变化：

| 维度 | 旧基线版 | 当前实现 |
|---|---|---|
| 入口签名 | `run_agent(message, mcp)` | 增加 `history / turn / context_meta`，会话由 `SessionStore` 事务管理 |
| 共享状态 | 函数内局部 `seq` / `last_off` | `_Timeline` + `RunContext` 引用共享，支持父子血缘与单调时间轴 |
| 工具轮数 | `MAX_TOOL_ROUNDS = 5`，上界 1–6 | `MAX_TOOL_ROUNDS = 10`，上界 1–10；子 Agent 2–3 圈 |
| 工具集合 | 内置天气 + MCP | 增加 `delegate_task` 元工具与 3 个角色子 Agent（`_run_subagent` 递归复用 `_execute_loop`） |
| 历史闭合 | 最终回答不写入 `messages` | 最终回答以 `role=assistant` 补写后随 `commit` 提交 |
| 计量语义 | `done.cost_cny` 反映最后一圈 | `total_usage` / `total_cost` 跨圈累加，并合并子 Agent 用量与费用 |

**已修复的缺陷**：`runner.py:659` 以 `if loop_result.get("error")` 判断错误并跳过 `commit`。修复前，主 Agent 在 `DeepSeekError` 与上限兜底时仅 `yield ("error", ...)`、未设置 `loop_result`，空字典导致该判断失效，后续 `loop_result["messages"]` 触发 `KeyError`。现已让这两处主 Agent 分支同样交回带 `error` 的 `loop_result`，并在 `tests/test_chat_integration.py` 补充 `test_deepseek_error_skips_commit_without_keyerror` 与 `test_tool_round_limit_skips_commit` 两条回归测试。
