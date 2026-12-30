# 多轮对话功能技术方案（方案 A：服务端内存会话）

> 状态：已实现（服务端内存会话存取、事务提交/回滚、按轮裁剪与裁剪预览、前端多轮卡片与轨迹按轮累加）。目标是在不破坏现有单次调用接口与执行轨迹可视化的前提下，为 Agent 增加基于 `session_id` 的多轮上下文能力。已实现能力清单见 `features.md`，运行与接口说明见 `README.md`，视觉与交互规范见 `design-contract.md`。

## 1. 目标与范围

### 1.1 目标

1. 同一会话内连续提问时，模型能够看到此前各轮的 `user` / `assistant` 及完整工具调用闭环，实现指代消解（「那明天呢」「把第二个文件再展开」）与任务延续。
2. 会话状态由服务端管理，前端只持有 `session_id` 与展示用副本；支持「新会话」主动清空与空闲自动回收。
3. 保持执行流水、时间线与 Span 详情的真实性：LLM 与 Context Span 的 INPUT 必须等于实际发送给 DeepSeek 的完整 `messages`。

### 1.2 非目标

- 不做跨进程重启的会话持久化（演进方向见第 9 节）。
- 不做摘要压缩 / 向量记忆 / 长期记忆（本方案只做整轮滑动窗口裁剪）。
- 不做多用户鉴权与租户隔离（当前服务定位为本地单用户开发工具）。
- 不改变 CLI 的单次调用行为（`python -m agent "..."` 仍为单次对话）。

## 2. 现状定位与约束

| 位置 | 现状 | 多轮改造影响 |
|---|---|---|
| `agent/runner.py:51` | `run_agent(message, mcp=None)`，无会话参数 | 增加只读 `history` 入参；增加内部 `commit` 事件 |
| `agent/runner.py:60` | `messages = [{"role": "user", "content": message}]` | 改为 `[*history, {"role": "user", "content": message}]` 的工作副本 |
| `agent/runner.py:137/147/153` | 文案写死「单次对话」「仅携带当前消息」「无历史、无记忆」 | 改为动态描述历史条数、轮次与裁剪结果 |
| `agent/runner.py:388` | 回答 Span 写死「本次请求未保留会话状态」 | 改为「第 N 轮，会话已保留 M 轮」 |
| `agent/runner.py:395` | `done` 事件返回 `answer/usage/cost_cny/model/loops/tools` | 增加 `turn`、`session_id`（由 server 注入） |
| `agent/server.py:42` | `ChatRequest(message)` | 增加可选 `session_id: str \| None = None` |
| `agent/server.py:88/124` | 直接 `run_agent(message, mcp=mcp_manager)` | 通过 `SessionStore` 读取快照、持锁执行、成功后提交 |
| `agent/trace.py` | `clip()` 统一截断至 8000 字符 | 复用；`_visible_messages()` 已覆盖完整 `messages` |
| `index.html:1075` | `sendChat()` 每次 `EVENTS = []` 并重建 `sessionId` | 改为多轮回复卡列表 + 轨迹按轮累加 + 新会话按钮 |
| `index.html:1186` | `body: JSON.stringify({ message: text })` | 携带 `session_id` |

**协议硬约束**：DeepSeek Chat Completions 兼容 OpenAI 格式，历史中每条 `role=tool` 消息必须存在前置 `assistant.tool_calls` 中与之匹配的 `tool_call_id`，且整组消息顺序不可被打乱；否则接口返回 400。因此历史必须以「轮」为原子单位增删，不能按单条消息截断。

## 3. 总体架构

```text
前端 index.html                  FastAPI server.py                  SessionStore(session.py)        run_agent(runner.py)
   │ POST /api/chat/stream            │                                    │                              │
   │ { message, session_id? } ───────►│                                    │                              │
   │                                  │ prepare(session_id, message) ────►│ 锁 + 裁剪 + 返回只读快照      │
   │                                  │◄──────────── history, turn_no ────│                              │
   │                                  │ run_agent(message, history) ───────────────────────────────────►│
   │◄──────── SSE span/phase/delta ───│◄─────────────────────────────────────────────────────────────────┤
   │                                  │◄────────── commit(messages) ────────────────────────────────────┤
   │                                  │ commit(session_id, messages) ───►│ 写入历史 + 释放锁            │
   │◄──────── done(session_id) ───────│                                    │                              │
```

职责边界：

- **`agent/session.py`（新增）**：唯一的会话状态所有者；负责 ID 分配、消息事务、上下文预算裁剪、并发锁与空闲回收。不感知 HTTP 或 SSE。
- **`agent/runner.py`**：保持执行引擎无状态；基于传入的只读 `history` 构造工作副本，产出与现在完全一致的 `(sse_type, data)` 事件流，并在成功结束时追加一次 `("commit", {"messages": [...]})` 内部事件。
- **`agent/server.py`**：编排事务边界——`prepare` → 消费 `run_agent`（`commit` 事件不转发给 SSE，交由 `store.commit`）→ 失败/断开回滚 → 在 `done` 中注入 `session_id` 与 `turn`。
- **`index.html`**：管理本地展示副本与 `session_id`，负责多轮卡片渲染与轨迹分段。

## 4. 会话存储设计（`agent/session.py`）

### 4.1 数据结构

```python
@dataclass
class TurnRecord:
    turn: int                 # 会话内从 1 递增
    user: str
    answer: str
    usage: dict[str, Any]
    cost_cny: float
    loops: int
    tools: list[str]
    created_at: float         # time.time()

@dataclass
class Session:
    id: str                   # secrets.token_urlsafe(9)，12~16 字符
    messages: list[dict[str, Any]]   # 完整 OpenAI messages 序列
    turns: list[TurnRecord]          # 按轮汇总，供裁剪与统计
    created_at: float
    updated_at: float
    version: int              # 每次 commit +1，用于调试与竞争检测
```

`SessionStore` 内部维护 `dict[str, Session]` 与 `dict[str, asyncio.Lock]`。锁随会话创建、随会话删除；`get_lock(session_id)` 保证同一会话串行、不同会话并行。

### 4.2 事务语义

| 方法 | 行为 |
|---|---|
| `prepare(session_id, message, settings)` | ① `session_id` 为空或不存在时新建会话并生成新 ID；② 取锁（`await lock.acquire()`）；③ 对现有 `messages` 按第 5 节规则裁剪，得到 `base_messages`；④ 返回 `(session, base_messages, turn_no, evicted_turns)`。**此时不把本轮 `user` 写入 `session.messages`**。 |
| `commit(session_id, messages, turn_summary)` | 用本轮工作副本整体覆盖 `session.messages`，追加 `TurnRecord`，更新 `updated_at` 与 `version`，释放锁。 |
| `rollback(session_id)` | 丢弃本轮变更，释放锁；会话保留此前历史。 |
| `reset(session_id)` | 删除会话及其锁（若不存在则幂等返回成功）。 |
| `sweep()` | 跳过持锁会话，先清理空闲超过 `SESSION_TTL_MINUTES` 的会话，再在总数严格大于 `MAX_SESSIONS` 时按 `updated_at` 最旧优先淘汰至 `MAX_SESSIONS` 以内（同步删库）。 |

**关键决策：失败不污染历史。** 只有 `run_agent` 完整产出最终回答并发出 `commit` 才写入；API 错误、密钥缺失、工具轮数超限、客户端 `AbortError` 一律 `rollback`。这样用户重试不会在历史中留下孤立 `user` 或半闭环的 `assistant.tool_calls`。

### 4.3 并发与生命周期

- SSE 长连接期间锁持续持有，直至 `done` / `error` / 生成器被取消；`server.py` 用 `try ... finally` 兜底释放，避免客户端断开导致死锁。
- 同一 `session_id` 的并发请求按到达顺序排队；前端在 `state.busy` 时禁用发送按钮，构成第一层保护。
- `sweep()` 在启动 `open()` 加载后、每次 `prepare()` 入口与 `GET /api/sessions`（`list_summaries(settings)`）调用（惰性清理，无后台定时任务，详见 `tech-design/session-persistence.md` §4.4 与 `README.md`「会话回收阈值」）；FastAPI `lifespan` 退出时调用 `session_store.close()` 释放内存与连接、保留库文件。
- 配置项（写入 `.env.example` 与 `config.py`）：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `SESSION_TTL_MINUTES` | `30` | 会话空闲超时（分钟，最小 `1`），按最后一次对话 `commit()` 的 `updated_at` 计算 |
| `MAX_SESSIONS` | `100` | 服务端活跃会话总数上限（最小 `1`，非单会话轮数上限）；严格大于才触发 LRU，按最久未对话更新淘汰并同步删 SQLite 行 |
| `MAX_HISTORY_TURNS` | `10` | 单会话最多回溯的历史轮数 |
| `MAX_HISTORY_CHARS` | `48000` | 历史消息 `content` 累计字符预算（粗控 token 成本） |

## 5. 上下文组织与裁剪算法

### 5.1 一轮消息的完整形态

```text
[user]                                  # 本轮提问
[assistant(tool_calls=[...])]           # 仅当模型决定调用工具时出现
[tool(tool_call_id=...) , ...]          # 与上一条的 id 一一对应
... 最多 MAX_TOOL_ROUNDS = 5 圈 ...
[assistant(content=answer)]             # 本轮最终回答（即使为空也占位）
```

规则：

1. `reasoning_content` **不写入**历史，仅用于当轮思考链展示，避免回传时协议不兼容与 token 浪费。
2. 工具决策轮的前导文本（`runner.py:241` 的 `reset` 场景）不单独作为 `assistant` 消息落库；以带 `tool_calls` 的那条 `assistant` 消息为准。
3. 达到 `MAX_TOOL_ROUNDS` 上限而报错的轮次不提交历史（`rollback`）。
4. 最终回答写入 `{"role": "assistant", "content": answer}`，保证相邻两条 `user` 之间必有 `assistant` 应答。

### 5.2 裁剪算法

输入：`session.messages`、`session.turns`、当前 `turn_no`、预算 `MAX_HISTORY_TURNS` / `MAX_HISTORY_CHARS`。

1. 以 `TurnRecord` 为单位，从最旧一轮开始计算丢弃量：
   - 保留轮数不超过 `MAX_HISTORY_TURNS`；
   - 保留消息的 `content` 累计字符数不超过 `MAX_HISTORY_CHARS`；
   - 至少保留最新 1 轮历史，当前轮 user 永不裁剪；若预算连最新 1 轮都放不下，则保留该轮并按第 3 条压缩其内部长文本，而非丢弃整轮。
2. 定位最早保留轮的起始消息下标：按 `TurnRecord` 记录每轮在 `messages` 中的 `[start, end)` 区间，直接切片 `messages[start:]`，保证切片落在轮边界上。
3. 若**单轮自身**超出 `MAX_HISTORY_CHARS`（典型原因是 MCP 返回 12000 字符 × 多次工具调用），不丢弃该轮，而是对其 `role=tool` 的消息内容做字段级截断：保留 JSON 结构，仅缩短结果内容文本并附加 `...[truncated]` 标注，避免破坏 `tool_call_id` 与 JSON 可解析性。
4. 返回 `evicted_turns`（被丢弃轮数）与 `truncated_tools`（被截断工具消息数），由 `runner.py` 写入 Context Span 的 OUTPUT，保证裁剪行为可观测。

## 6. 接口契约

### 6.1 请求与响应

| 项 | 定义 |
|---|---|
| `ChatRequest` | `message: str`（保留，`min_length=1, max_length=20000`）<br>`session_id: str \| None = None`（省略或空串表示开启新会话） |
| `POST /api/chat`（非流式） | 顶层响应新增 `session_id: str`、`turn: int`；其余字段不变 |
| `POST /api/chat/stream`（SSE） | `done` 事件新增 `session_id: str`、`turn: int`；其余事件类型 `span / phase / delta / reasoning / reset / error` 保持原结构 |
| `phase` 事件 | 可选新增 `turn: int`（与现有 `round` 区分：`round` 是工具推理圈，`turn` 是对话轮次）；旧前端忽略未知字段即可 |
| `POST /api/session/reset` | 请求体 `{"session_id": "..."}`，响应 `{"ok": true, "session_id": "..."}`；会话不存在时幂等成功 |
| `GET /api/health` | 新增 `sessions: {"active": int, "max": int, "ttl_minutes": int}` |

**未知 `session_id` 处理**：服务重启后前端可能仍携带旧 ID。此时按新会话处理并分配新 ID，通过 `done.session_id` 回传，前端更新本地 ID；不返回 404，以免打断输入。

### 6.2 `run_agent` 内部事件协议

```python
async def run_agent(
    message: str,
    mcp: MCPManager | None = None,
    *,
    history: list[dict[str, Any]] | None = None,
    turn: int = 1,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
```

- `messages = [*(history or []), {"role": "user", "content": message}]` 作为本轮工作副本，循环内所有 `append` 只修改该副本。
- 成功生成最终回答后，先 `yield ("commit", {"messages": messages, "usage": ..., "answer": answer, ...})`，再 `yield ("done", {...})`。
- `server.py` 消费 `commit` 事件调用 `store.commit()`，且**不将其转为 SSE 帧**；CLI 与非流式接口忽略该事件类型即可。
- 调用方只传 `history`，不传 `Session` 对象，保证 `run_agent` 无状态、可单测。

## 7. 前端改造（`index.html`）

### 7.1 会话状态模型

`LIVE_SESSION` 扩展为：

```js
{
  sessionId: null,        // 服务端分配，首轮 done 后写入
  task: '...',            // 现有字段，执行任务标题
  turns: [],              // [{ ask, answer, reasoning, phase, durationMs, usage, costCny, loops, error }]
  eventsByTurn: []        // 每轮独立的 span 数组，用于「只看本轮 / 全部轮次」切换
}
```

当前进行中的一轮仍由 `state.liveAsk / liveAnswer / liveReasoning / livePhase / liveError` 承载；`done` 或 `error` 时归档进 `LIVE_SESSION.turns`，并清空 live 字段。

### 7.2 交互与渲染

1. **左侧会话区**：由单张工业回执卡改为按时间顺序排列的**多轮卡片列表**，每轮保留现有顶部状态栏（铭牌 `RUN`/`DONE`/`ERR`、阶段标题、计时）、可折叠思考过程、轻量 Markdown 正文与 token/费用回执；新增轮次序号 `T01 / T02 ...`。用户提问气泡按轮同步展示，滚动策略沿用 `stickChat`。
2. **新会话按钮**：置于输入区上方（或 `chatPlaceholder` 同行的右侧），点击调用 `POST /api/session/reset`，成功后清空 `LIVE_SESSION.turns`、`EVENTS`、`LIVE_SESSION.sessionId` 并重新 `initLive()`；进行中时禁用。
3. **右侧执行流水累加**：`sendChat()` 不再无条件 `EVENTS = []`。服务端每轮 `seq` 从 1 开始，前端维护 `seqOffset`，对收到的 `msg.seq` 加上当前偏移后再 `upsertLiveEvent()`；本轮结束时 `seqOffset += 本轮最大 seq`。时间线按累计偏移单调排列，可跨轮对比工具调用。
4. **「只看本轮 / 全部轮次」开关**：默认「全部轮次」，切换时只改变参与渲染的 span 切片（`eventsByTurn` 已按轮归档），不影响 `upsert` 与统计口径。底部控制条保持现有暂停/重放/统计功能，统计增加「会话累计轮次与费用」。
5. **文案调整**：输入框 placeholder 改为「输入消息，与 Agent 多轮对话…」；`metaSessionId` 展示服务端短 ID；Context Span 标题展示「N 条历史 + 1 条 user 消息 + K 个工具」。

### 7.3 视觉约束

沿用 `design-contract.md`：不新增圆角、光晕或状态色；轮次序号与「新会话」按钮使用既有安全黄描边 + 硬角方形控件；卡片间距沿用 48px 钢架参考线的整数倍。

## 8. 测试与验收要点

| 用例 | 预期 |
|---|---|
| 连续两轮指代（「北京今天天气如何？」→「那明天呢？」） | 第二轮 LLM Span 的 `payload.input.messages` 包含首轮 `user`/`assistant`，回答正确解析「明天」 |
| 工具调用闭环后继续提问 | 历史保留 `assistant.tool_calls` 与 `tool` 消息对，无协议 400 |
| 不传 `session_id` 的两次请求 | 各自独立会话，互不共享历史（向后兼容） |
| 传入未知 `session_id` | 自动新建会话并在 `done.session_id` 返回新 ID |
| API 报错 / 密钥缺失后重试 | 本轮 `user` 未写入历史，下一轮上下文不出现孤立消息 |
| 客户端中途断开 SSE | `finally` 中 `rollback` 并释放锁；同会话下一请求可正常执行 |
| 超过 `MAX_HISTORY_TURNS` | 按整轮从旧到新淘汰；Context Span OUTPUT 显示淘汰轮数；切片不破坏 `tool_call_id` 配对 |
| 同 `session_id` 并发两次请求 | 后到请求等待锁释放后基于已提交历史执行，无消息交错 |
| 空闲 TTL / `MAX_SESSIONS` 超限 | 最久未更新的会话被回收，`/api/health.sessions.active` 相应下降 |
| 前端「新会话」 | 左侧卡片、右侧轨迹与 `session_id` 全部清空，行为回到首轮 |

## 9. 风险与后续演进

| 风险 | 缓解 |
|---|---|
| 每轮重发历史导致 token 与 `¥` 费用线性增长 | 整轮预算 `MAX_HISTORY_TURNS` + 字符预算 `MAX_HISTORY_CHARS`；Context Span 与费用回执保持透明 |
| 进程重启丢失会话 | 当前为本地开发工具可接受；如需持久化，演进方案 C：以 `session_id` 为键将会话写入 SQLite（或 JSONL），启动时加载活跃会话 |
| 工具结果体积大，挤压上下文 | 单轮超限时对 `role=tool` 内容做字段级截断并标注；工具侧已有 `MAX_RESULT_CHARS = 12000` 上限 |
| 历史增长扩大提示注入影响面 | Filesystem 保持只读白名单，工具输出始终作为 `role=tool` 数据而非指令；不做自动执行敏感操作 |
| 内存会话被滥用 | `MAX_SESSIONS` 上限 + TTL 惰性清理；本地监听默认 `127.0.0.1` |

## 10. 实施顺序

1. 新增 `agent/session.py`（`Session` / `TurnRecord` / `SessionStore` / 裁剪算法）与 `config.py` 四项配置，同步更新 `.env.example`。
2. 改造 `agent/runner.py`：`history` / `turn` 入参、工作副本、`commit` 事件、动态 Context/Answer Span 文案。
3. 改造 `agent/server.py`：`ChatRequest.session_id`、事务编排、`/api/session/reset`、`/api/health.sessions`。
4. 改造 `index.html`：多轮回复卡列表、新会话按钮、轨迹按轮累加与 `seqOffset`、轮次切换开关。
5. 按第 8 节逐项验证，更新 `README.md` 与 `features.md` 中的单次对话表述。

相关文档：后续若引入持久化或摘要记忆，另起 `tech-design/session-persistence.md`，不覆盖本方案。
