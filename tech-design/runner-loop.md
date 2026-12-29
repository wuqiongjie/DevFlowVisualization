# Runner 执行循环流程（`agent/runner.py`）

> 本文依据当前源码逐项核对，描述**现有单次对话 Agent** 的执行循环与事件时序；多轮对话改造设计见 `multi-turn-chat.md`，已实现能力清单见 `features.md`。行号以本文撰写时的 `runner.py`（402 行）为准。

## 1. 入口与初始化

```python
async def run_agent(
    message: str,
    mcp: MCPManager | None = None,
) -> AsyncIterator[tuple[str, dict[str, Any]]]
```

`run_agent` 是一个异步生成器，逐条 `yield ("sse_type", data)`。SSE 流式接口、非流式接口与 CLI 共用这同一套事件流，因此三者看到的轨迹完全一致。

初始化阶段建立以下状态：

| 变量 | 初值 | 作用 |
|---|---|---|
| `started` | `time.perf_counter()` | 时间轴起点，供 `elapsed()` 计算相对偏移 |
| `s` / `client` | `get_settings()` / `DeepSeekClient(s)` | 配置与模型客户端（每次请求读取最新 `.env`） |
| `mcp_tools` / `all_schemas` | `mcp.schemas` / `[*TOOL_SCHEMAS, *mcp_tools]` | 内置 `get_weather` + MCP 工具的函数声明 |
| `messages` | `[{"role": "user", "content": message}]` | 本次请求的完整消息序列，**仅含当前一条 user 消息，无历史** |
| `seq` / `last_off` | `0` / `-1.0` | 事件序号与单调时间轴游标 |

三个内部闭包：

- `elapsed()`：返回毫秒偏移，并保证 `last_off = max(cur, last_off + 1.0)`，使相邻事件在时间线上至少相差 1ms，避免重叠。
- `next_seq()`：自增序号，前端按 `seq` 对 Span 做 upsert。
- `llm_event(...)`：统一构造 LLM Span，标题与描述随 `active / tool_calls / error_desc` 三种状态变化；`payload.input` 始终由 `_llm_payload()` 基于当前 `messages` 快照重建（经 `_visible_messages()` 截断至 8000 字符）。

## 2. 全流程总览

```mermaid
flowchart TD
    A["入口 run_agent(message, mcp)"] --> B["S0 user Span · seq=1"]
    B --> C["S1 context Span · seq=2<br/>1 条 user + K 个工具"]
    C --> D{"mcp 有握手报告或启动错误?"}
    D -- 是 --> E["S2 tool:mcp Span · seq=3"]
    D -- 否 --> F
    E --> F["主循环 round_no = 1 .. 6"]

    F --> G["L1 active LLM Span + phase:thinking"]
    G --> H["L2 client.stream_chat(messages, tools)"]
    H -->|"delta / reasoning / tool_planning / tool_calls / usage"| I["推送 delta / reasoning / phase 事件"]

    H --> J{"DeepSeekError?"}
    J -- 是 --> K["错误 LLM Span + error 事件 → return"]
    J -- 否 --> L{"calls 非空 且 round_no <= 5?"}

    L -- 是 --> M["L4 工具分支"]
    M --> M1["前导文本则 reset"]
    M1 --> M2["终态 LLM Span（tool_calls 决策）"]
    M2 --> M3["context Span：追加 assistant.tool_calls"]
    M3 --> M4["逐条执行工具<br/>active Span + phase → 执行 → 同 seq 终态 Span"]
    M4 --> M5["追加 tool 消息 + context Span：工具结果回填"]
    M5 --> F

    L -- 否 --> N["L5 最终回答分支"]
    N --> N1["终态 LLM Span（answer）"]
    N1 --> N2["answer Span + done 事件 → return"]

    F -->|"循环自然结束（当前不可达）"| O["L6 error：工具轮数上限"]
```

## 3. 前置阶段（S0–S2）

| 阶段 | 节点 | 标题要点 | 载荷 |
|---|---|---|---|
| S0 | `user` | `用户提问 · {truncate(message)}` | `input` 为原始提问，`output` 为入队确认（字符数） |
| S1 | `context` | `组装上下文 · 1 条 user 消息 + {len(all_schemas)} 个工具` | `input` 为 `{messages, tools}` 快照，`output` 说明无历史、无记忆 |
| S2（条件触发） | `tool:mcp` | `MCP 服务连接 · {n} 个已连接 / {m} 个工具可用` | `input` 为 `initialize`/`tools/list` 方法摘要，`output` 为 `connected` 与 `errors` 快照 |

S2 仅在 `mcp is not None and (mcp.init_reports or mcp.startup_errors)` 时推送，反映的是服务启动阶段已完成的 stdio 握手与工具发现缓存，本阶段**不新建 MCP 连接**。

## 4. 主循环详解（L1–L6）

循环上界为 `for round_no in range(1, MAX_TOOL_ROUNDS + 2)`，其中 `MAX_TOOL_ROUNDS = 5`，即 `round_no` 取 1–6。这里的 `round_no` 是**工具推理圈**（同一轮用户提问内可有多圈），不是对话轮次。

### L1 发起推理

先以相同 `seq_llm` 推送 `active=True` 的 LLM Span（标题「正在决策」，OUTPUT 为「等待模型流式输出…」），再推送 `phase: {"phase": "thinking", "round": round_no}`。目的：让前端在模型响应到达前即进入等待状态。

### L2 消费流式响应

`client.stream_chat(messages, tools=all_schemas)` 逐块解析 DeepSeek SSE，产出五类内部项，映射如下：

| 内部 `item.type` | 触发条件 | 对外 SSE 事件 | 副作用 |
|---|---|---|---|
| `delta` | `delta.content` 非空 | 首次推 `phase: generating`，随后 `delta` | 追加到 `parts`；前端同步刷新回复正文与最后一个 LLM Span 的 `payload.output` |
| `reasoning` | `delta.reasoning_content` 非空 | 首次推 `phase: reasoning`，随后 `reasoning` | 追加到 `think_parts`；前端同步写入 `span.think` |
| `tool_planning` | 首次出现 `delta.tool_calls` | `phase: tool_planning` | 标记工具规划阶段 |
| `tool_calls` | 流结束且已拼接出工具调用 | 不直接推送 | 归一化 `{id, name, arguments(dict)}`，写入 `calls` / `round_usage` / `round_model` |
| `usage` | 流结束且无工具调用 | 不直接推送 | 写入 `round_usage` / `round_model` |

### L3 异常分支

捕获 `DeepSeekError`（密钥缺失、HTTP 401/403/404、网络异常、响应格式异常、流内 `error` 块），以同一 `seq_llm` 推送带 `error=True` 与 `errorDesc` 的 LLM Span，随后推送 `error` 事件并 `return`。

### L4 工具决策分支

进入条件：`calls and round_no <= MAX_TOOL_ROUNDS`（即前 5 圈）。按序执行：

1. **前导文本清理**：若工具决策轮同时输出了 `text`，推送 `reset` 事件清空前端回复气泡，避免前导文本与后续最终回答拼接。
2. **终态 LLM Span**：同 `seq_llm` 覆盖 L1 的 active 帧，携带 `usage`、`cost`、`reasoning` 与 `tool_calls` 决策 JSON（`payload.output`）。注意此帧的 `payload.input` 仍是追加 `assistant` 之前的 `messages` 快照。
3. **参数回填 Span**：`node=context`、`ctx="{len(messages)+1} 条消息"`，说明追加 1 条 `assistant.tool_calls` 消息。
4. **追加 assistant 消息**：`{"role": "assistant", "content": text or None, "tool_calls": [...]}`。
5. **逐条执行工具**（每个 `call` 生成一个 `seq_tool`）：
   - 路由判定优先级：① MCP 工具（`mcp.mcp_route(name)`）→ `node` 由 `tool_nodes` 映射、INPUT 为标准 JSON-RPC `tools/call`、`channel="mcp"`、`phase: mcp_call`；② 内置 `get_weather` → `node=tool:weather`、`channel="builtin"`、`phase: tool_call`；③ 其他 → `node=tool:other`，仍调用 `call_tool()` 返回「未知或不可用工具」。
   - **双帧推送**：先推 `active=True` 的 Span 与对应 `phase` 事件（含 `tool`/`label`/`brief` 等展示元数据），再真正执行 `mcp.call_tool()` 或 `call_tool()`；完成后以**相同 `seq_tool`** 推送终态 Span，覆盖 active 帧，附 `error` 标记与工具结果 JSON（`payload.output`，经 `clip()` 截断）。
   - **追加 tool 消息**：`{"role": "tool", "tool_call_id": call_id, "content": json.dumps(result, ensure_ascii=False)}`。
6. **结果回填 Span**：`node=context`、标题含当前消息总数，说明追加 `len(results)` 条 tool 结果并进入第 `round_no + 1` 圈。
7. `continue` 进入下一圈推理。

### L5 最终回答分支

当 `calls` 为空（或 `round_no > MAX_TOOL_ROUNDS`）：

1. 以 `seq_llm` 推送终态 LLM Span，`payload.output` 为回答原文（`clip()` 截断）。
2. 推送 `answer` Span，记录回答字符数与「单次对话结束，本次请求未保留会话状态」。
3. 推送 `done` 事件：`{answer, usage, cost_cny, model, loops, tools}` 并 `return`。

### L6 轮数上限兜底

循环结束后 `yield ("error", {"message": "已达到最多 5 轮工具调用上限，请简化问题后重试。"})`。

> **源码事实提示**：由于循环上界为 `range(1, MAX_TOOL_ROUNDS + 2)`（1–6），第 6 圈必然不满足 `round_no <= 5`，从而落入 L5 并 `return`；因此 L6 的 `error` 分支在当前代码中实际不可达。第 6 圈若模型仍返回工具调用，会以空回答（或前导文本）结束。这与 `README.md` 中「达到上限仍未产出最终回答时返回明确错误提示」的表述存在偏差，后续修正应将上界改为 `range(1, MAX_TOOL_ROUNDS + 1)` 或显式处理第 5 圈后的溢出。

## 5. 事件与 Span 时序

一次含 1 个工具调用的请求，典型事件序列如下（`seq` 省略具体数值）：

| 序 | SSE 事件 | `seq` 行为 | 说明 |
|---|---|---|---|
| 1 | `span` (`user`) | 新建 | 用户提问入队 |
| 2 | `span` (`context`) | 新建 | 组装上下文与工具清单 |
| 3 | `span` (`tool:mcp`) | 新建（条件） | MCP 握手快照 |
| 4 | `span` (`llm`, `active=true`) | 新建 | 第 1 圈推理开始 |
| 5 | `phase` (`thinking`) | — | 前端状态机 |
| 6 | `phase` (`generating` / `reasoning` / `tool_planning`) + `delta` / `reasoning` | — | 流式增量 |
| 7 | `span` (`llm`, 终态) | **覆盖 4** | 工具调用决策或最终回答 |
| 8 | `span` (`context`) | 新建（工具分支） | 追加 `assistant.tool_calls` |
| 9 | `span` (`tool`, `active=true`) + `phase` (`mcp_call`/`tool_call`) | 新建 | 工具执行开始 |
| 10 | `span` (`tool`, 终态) | **覆盖 9** | 工具执行结果 |
| 11 | `span` (`context`) | 新建（工具分支） | 追加 `tool` 结果 |
| 12 | … | … | 第 2 圈及以后重复 4–11 |
| 13 | `span` (`answer`) | 新建 | 最终回答入账 |
| 14 | `done` | — | 汇总 `answer/usage/cost_cny/model/loops/tools` |

`reset` 事件只出现在工具决策轮带前导文本时，用于清空前端累计的增量正文；`error` 事件出现在 `DeepSeekError` 或轮数兜底时。

## 6. 消息序列与计量语义

**消息演化**（带一次工具调用）：

```text
初始:  [user]
L4-4:  [user, assistant(tool_calls=[...])]
L4-5:  [user, assistant(tool_calls=[...]), tool(tool_call_id=...)]
L5 返回: 最终回答不写入 messages，仅随 done 事件与 answer Span 输出
```

**用量与费用**：每圈 `round_usage` 覆盖外层 `usage`（`runner.py:234`），因此 `cost = estimate_cost(s, usage)` 与 `done.cost_cny` 反映的是**最后一圈**的 token 用量与人民币费用，而非整次请求所有推理圈的累计。`reasoning` 则跨圈累加（`runner.py:237`），但单个 LLM Span 的 `span.think` 只展示当圈 `think_parts`。

**载荷截断**：`clip()` 统一限制在 8000 字符并标注原始长度；`_visible_messages()` 对 `messages` 中每条 `content` 与 `tool_calls.function.arguments` 逐一截断，保证 SSE 帧体积可控。

## 7. 下游消费方式

| 入口 | 文件 | 消费方式 |
|---|---|---|
| SSE 流式 | `agent/server.py:118` `chat_stream` | 原样 `_sse(kind, data)` 转发 |
| 非流式 | `agent/server.py:73` `chat` | `span` 按 `seq` 存入字典并排序输出；`delta`/`reset` 拼装 `answer`；`done` 提取计量字段 |
| CLI | `agent/__main__.py` | `delta` 拼接正文、`reset` 清空、`tool` 终态帧打印 `[TOOL]`、`done` 打印统计 |

## 8. 与多轮改造的衔接点

当前循环的关键单次对话假设集中在 `runner.py:60`（`messages` 只含当前 user）、`runner.py:137/147/153/388`（写死的上下文与结束文案）、`runner.py:51`（无 `history` 入参），以及第 6 节所述的用量覆盖与 L6 不可达问题。此外，L5 分支并未把最终回答追加为 `assistant` 消息，因此当前 `messages` 在工具调用轮后停留在 `tool` 消息结尾；多轮方案需在工作副本中补写最终 `assistant` 消息后再提交历史。多轮设计见 `multi-turn-chat.md`，其中将 `history` 作为只读入参、由 `SessionStore` 负责事务与裁剪，本循环的消息演化逻辑与事件时序保持不变。
