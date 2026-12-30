# 通用 Agent 执行流程与概念词典

> 本文基于公开资料梳理通用 LLM Agent 的标准执行链路、主流控制范式与核心术语，并建立与本项目（`DevFlowVisualization`）真实事件模型的映射关系。
> 定位：概念参考与术语对齐文档；视觉与交互规范见 `design-contract.md`，实现说明见 `README.md`。

---

## 1. 什么是 Agent：边界与定义

**Agentic System（智能体系统）** 是「LLM + 工具 + 状态 + 循环」的组合系统。Anthropic 在 *Building effective agents* 中给出的关键架构区分是：

| 类型 | 控制流由谁决定 | 特征 | 适用 |
|---|---|---|---|
| **Workflow（工作流）** | 预定义代码路径 | LLM 与工具按固定编排执行，可预测、成本稳定 | 步骤可提前枚举的任务 |
| **Agent（智能体）** | LLM 动态决定下一步与工具使用 | 自主循环、依环境反馈调整策略 | 路径无法预先确定的探索型任务 |

两者的共同基座是 **Augmented LLM（增强型 LLM）**：在基础模型之上叠加检索（RAG）、工具（Tools）与记忆（Memory）三类能力。工程上应优先选择能满足需求的最简单形态；Agent 以延迟与 token 成本换取任务完成率，且错误会沿多轮循环累积。

---

## 2. 通用执行流程（标准循环）

无论采用哪一种框架，通用 Agent 的执行本质上都是「感知 → 规划/推理 → 行动 → 观察 → 更新上下文」的闭环，直至达成目标或触发终止条件。

```mermaid
flowchart TD
    A[接收用户目标 Goal] --> B[组装上下文 Context Assembly<br/>系统提示 + 历史 + 工具定义 + 检索结果]
    B --> C[推理与决策 Reason / Plan<br/>LLM 输出文本或结构化 tool_calls]
    C --> D{是否存在工具调用?}
    D -- 否 --> G[生成最终回答 Final Answer]
    D -- 是 --> E[宿主执行工具 Act<br/>权限校验 + 参数解析 + 工具运行]
    E --> F[观察与回填 Observe<br/>将 Observation 写入 messages]
    F --> B
    G --> H[结束：返回结果 / 统计 / 追踪落盘]
    C -. 达到最大轮数或异常 .-> H
```

### 2.1 单次循环的四步职责划分

| 步骤 | 执行主体 | 具体动作 |
|---|---|---|
| 1. **Perceive / Observe（感知）** | Host → LLM | 将目标、对话历史、上一轮工具输出拼装为 prompt / messages |
| 2. **Plan / Reason（规划）** | LLM | 选择下一步动作，输出自然语言思考与/或结构化函数调用请求 |
| 3. **Act（行动）** | **Host Runtime（宿主）** | 校验权限、执行工具调用。**LLM 本身不直接执行代码或外部操作** |
| 4. **Check / Update（检查与更新）** | Host + LLM | 工具结果回填上下文，判断是否继续循环、换策略或终止 |

### 2.2 一次完整运行的生命周期阶段

1. **初始化（Init）**：加载配置、系统提示与工具清单；建立 MCP 等外部服务连接并完成能力协商。
2. **上下文组装（Context Assembly）**：确定本轮进入 context window 的消息、工具 schema 与检索片段。
3. **循环推理（Loop）**：第 1–4 步往复，每一轮（Turn / Round）都可触发 0..N 次工具调用。
4. **终止（Termination）**：满足其一即结束——模型不再输出 `tool_calls`、达到最大轮数/步数上限、超时、权限拒绝或不可恢复错误。
5. **产出与观测（Output & Observability）**：返回最终回答、用量与费用统计，并输出可供回放的轨迹（Trace）。

---

## 3. 核心概念词典

### 3.1 架构与运行时

| 概念 | 英文 | 定义与要点 |
|---|---|---|
| 智能体 | Agent | 以 LLM 为推理引擎、能自主决定多步行动并使用工具达成目标的系统 |
| 智能体系统 | Agentic System | Workflow 与 Agent 的统称，强调「多步 + 工具 + 状态」而非单次问答 |
| 增强型 LLM | Augmented LLM | 叠加了检索、工具、记忆能力的 LLM，是 Agent 的最小构件 |
| 宿主 / 运行时 | Host / Runtime | 包裹模型的程序，负责 messages 维护、工具分发、权限控制、循环调度与终止判断；**动作的实际执行者** |
| 模型核心 | LLM Core | 提供语言理解、推理与工具调用决策的基础模型 |
| 环境 | Environment | 工具作用的外部世界（文件系统、浏览器、终端、API、数据库），返回结果作为观察 |
| 状态 | State | 跨轮维持的可变数据，包括 messages、计划、中间结果与累计用量 |
| 轮次 / 步 | Turn / Round / Step | 一次「调 LLM → 决策 → 可能调工具」的循环单位；必须设置硬上限以防死循环与 token 爆炸 |
| 执行轨迹 | Trajectory | 一次运行中按顺序记录的全部 Thought / Action / Observation 序列 |
| 系统提示 | System Prompt | 定义角色边界、能力范围、输出格式、决策准则与异常处理规则的指令；常以 `AGENTS.md` 等文件形式沉淀于项目 |

### 3.2 推理与控制范式

| 概念 | 英文 | 定义与要点 |
|---|---|---|
| 推理与行动 | **ReAct** (Reason + Act) | 2022 年 Yao 等提出：`Thought → Action → Observation` 交替循环。推理指导工具选择，观察修正推理依据，从而缓解纯推理的幻觉与纯行动的盲目。是主流框架的默认底座 |
| 思维链 | **CoT** (Chain-of-Thought) | 在给出答案前显式生成逐步推理文本；只依赖模型内部知识，不与外部交互 |
| 思维树 | **ToT** (Tree-of-Thought) | 生成多条推理分支并评估、择优或回溯，适用于需要探索与搜索的规划问题 |
| 先规划后执行 | **Plan-and-Execute** | Planner 一次性生成多步计划，Executor 逐步执行；若中途反馈计划失效则 **Re-Plan**。调用次数较少、可追踪性强，但初始假设错误会导致整体返工 |
| 编排器-执行器 | **Orchestrator-Worker** | Plan-and-Execute 的动态变体：Orchestrator 动态拆解并分派任务给 Worker，最后汇总结果 |
| 反思 / 自省 | **Reflection / Self-Reflection** | 「生成 → 评审 → 修正」的外循环，由评审模型、单元测试或规则检查输出质量 |
| 反射式改进 | **Reflexion** | 在 Reflection 基础上将失败原因转成自然语言经验教训写入记忆，供下次尝试复用；以语言反馈替代强化学习中的数值奖励 |
| 提示链 | **Prompt Chaining** | 将任务拆为固定顺序的 LLM 调用，前一步输出作为后一步输入，可插入程序化检查门（Gate） |
| 路由 | **Routing** | 先对输入分类，再分派到专用提示或子流程，避免单一提示覆盖所有场景时相互干扰 |
| 评估器-优化器 | **Evaluator-Optimizer** | 一个 LLM 生成候选，另一个 LLM 按标准评估并给出反馈，循环迭代至达标 |
| 思考链内容 | Reasoning / Thinking Content | 部分模型（如 DeepSeek reasoner）单独输出的推理文本字段（常见为 `reasoning_content`），可与可见正文分离展示 |

> 三种经典范式可叠加而非互斥：**ReAct 管「怎么走」，Plan-and-Execute 管「先走哪」，Self-Reflection 管「走得对不对」**。

### 3.3 工具、函数调用与协议

| 概念 | 英文 | 定义与要点 |
|---|---|---|
| 函数调用 | **Function Calling / Tool Calling** | 模型输出结构化 JSON（函数名 + 参数），由宿主解析执行；这是 Agent 调用工具的底层机制 |
| 工具定义 / Schema | Tool Definition | 向模型声明工具的名称、用途描述与 JSON Schema 参数；描述质量直接决定选型准确率，需写明适用场景与边界 |
| 工具分发 | Tool Dispatch | 宿主按 `tool_calls` 路由到本地内置函数或外部服务；独立调用可并行，有依赖的调用必须串行 |
| 工具编排与容错 | Tool Orchestration & Recovery | 针对超时、参数错误、权限不足等失败的分层策略：网络重试 → 工具降级 → 由 LLM 依据错误信息自我修复 |
| 模型上下文协议 | **MCP** (Model Context Protocol) | Anthropic 发起、现由 Linux Foundation / Agentic AI Foundation 治理的开放标准，以 JSON-RPC 2.0 统一 LLM 与外部工具/数据源的连接（类比 USB-C）。采用**宿主-客户端-服务器**架构：Host 管理多个 Client，每个 Client 与一个 Server 保持 1:1 对应关系；Server 仅接收必要上下文，完整对话历史留在 Host。注：2025 版本规范为有状态会话，2026 草案转向无状态请求，本项目的 SDK 2.x 实现以前者为准 |
| MCP 原语 | MCP Primitives | **Tools**（模型可调用的函数）、**Resources**（可读取的数据）、**Prompts**（可复用提示模板）；另有 Sampling / Elicitation / Roots 等服务端反向请求能力 |
| MCP 能力协商 | Capability Negotiation | 初始化阶段双方声明支持的能力（如 `tools`、`resources.subscribe`、`sampling`），会话中只使用已声明的特性 |
| MCP 工具发现与调用 | `initialize` / `tools/list` / `tools/call` | 握手后拉取工具清单并转换为模型 function schema，运行时以 `tools/call` JSON-RPC 请求执行，结果按协议封装回填 |
| MCP 传输 | stdio / Streamable HTTP | 本地子进程通过标准输入输出通信（stdio），远程服务通过 HTTP 传输 |
| 智能体间协议 | **A2A** (Agent2Agent) | Google 发起的开放协议，用于不同框架/厂商的 Agent 之间委派与协作；与 MCP 互补（MCP 连工具，A2A 连 Agent） |
| 计算机操作 | Computer Use | 通过模拟鼠标、键盘与屏幕截图直接操作 GUI，用于无 API / 无 MCP Server 的既有软件 |
| 检索增强生成 | **RAG** (Retrieval-Augmented Generation) | 从外部知识库检索相关片段注入上下文，降低事实性幻觉并突破模型参数知识时效限制 |
| 沙箱代码执行 | Sandboxed Code Execution | 在隔离环境运行模型生成的代码/命令，降低文件系统与网络安全风险 |

### 3.4 记忆与上下文工程

| 概念 | 英文 | 定义与要点 |
|---|---|---|
| 上下文窗口 | Context Window | 模型单次可处理的输入长度上限（以 token 计）；每轮工具输出都会追加并挤占窗口 |
| 短期记忆 | Short-term Memory | 当前会话/任务在 context window 中的消息历史，任务结束即消失 |
| 长期记忆 | Long-term Memory | 跨会话持久化的外部存储（文件、数据库、向量库、知识图谱），通常按需检索注入而非全量加载 |
| 工作记忆 | Working Memory | 复杂任务执行期间存放中间结果的草稿区（Scratchpad） |
| 情节 / 语义 / 程序性记忆 | Episodic / Semantic / Procedural Memory | 分别对应原始执行流水日志、提炼压缩后的经验摘要、可复用的技能与操作流程库 |
| 上下文工程 | **Context Engineering** | 系统性决定「哪些信息进入窗口、何时压缩、何时丢弃」的工程实践；随 Agent 长程化成为核心议题 |
| 上下文压缩与卸载 | Compaction / Summarization / Offloading | 窗口接近上限时做摘要续写、滑动窗口裁剪，或将中间结果写入外部笔记文件后再读回；子智能体仅回传浓缩摘要也是常见做法 |
| 混合记忆架构 | Hybrid Memory | 结合向量检索（语义）、图遍历（实体关系）、时间序列存储（事件先后）与 KV 暂存（会话态），弥补纯向量检索在时序与结构化事实上的短板 |

### 3.5 可观测性、流式与评估

| 概念 | 英文 | 定义与要点 |
|---|---|---|
| 追踪 | Trace | 一次请求的完整调用链，通常由一棵 Span 树构成，用于还原多步执行与归因 |
| 跨度 | Span | 一个有起止时间、名称与属性的操作单元，如 `invoke_agent`、`chat`、`execute_tool`；可嵌套形成父子关系 |
| 事件 | Event | Span 内部的时间点记录（如消息、状态变更、流式块），适合承载提示与输出内容以便按隐私策略过滤 |
| GenAI 语义约定 | OpenTelemetry GenAI SemConv | 标准化 `gen_ai.*` 属性与操作名（`chat` / `invoke_agent` / `execute_tool` / `create_agent`）、token 用量 `gen_ai.usage.input_tokens|output_tokens`、结束原因 `gen_ai.response.finish_reasons` 等；目前仍处 Development 阶段，需锁定版本 |
| 载荷 | Payload (Input / Output) | 每个执行单元的真实入参与出参（请求体、工具参数、返回文本），是调试幻觉与参数错误的关键证据；通常需截断与脱敏 |
| 流式输出 | Streaming / Delta | 以 SSE 等通道逐块推送生成增量，降低首字延迟；同时可推送阶段变更与中间 Span 以实现实时可视化 |
| Token 用量与费用 | Token Usage & Cost | 输入/输出 token 计数结合单价估算成本；多轮循环中每轮都会重新发送历史，成本随步数近似线性增长 |
| 评估基准 | Agent Eval / τ-bench | 针对多轮工具调用与真实业务流程（客服、预订等）的评测方法，衡量任务完成率与轨迹质量 |
| 安全边界 | Guardrail / Permission | 工具白名单、只读约束、用户授权确认、超时与最大步数上限；MCP 中由 Host 统一执行安全策略 |

### 3.6 多智能体协作

| 概念 | 英文 | 定义与要点 |
|---|---|---|
| 多智能体系统 | Multi-Agent System | 多个拥有独立提示、工具与上下文的智能体协同完成单一目标 |
| 层级 / 对等 / 辩论 | Hierarchical / Peer-to-peer / Debate | 分别对应「编排器 + 子智能体」「直接消息互通」「多视角争论后综合」 |
| 交接 | Handoff | 将任务从当前 Agent 转交给专用 Agent（如分诊 → 编码 → 搜索） |
| 子智能体 | Subagent | 在主会话之外独立上下文中运行的辅助智能体，通常只向主智能体回传摘要，用于节省主窗口并支持并行扇出（Fan-out） |
| 上下文隔离 | Context Isolation | 各 Agent / MCP Server 持有独立上下文，避免相互污染与越权读取 |
| 协调模式 | Collaboration / Critique / Voting | 并行分工、交叉评审、多票表决等组合方式 |

---

## 4. 与本项目实现的映射

本项目的真实运行时为 Python FastAPI + DeepSeek 的多轮对话 Agent：通过服务端会话保存完整的 `messages` 历史与工具调用闭环，支持可选按轮裁剪控制上下文长度，并落地 L1 同步串行子 Agent 委派（独立上下文 + 工具白名单 + 摘要回填）；跨会话持久化（L1）与跨会话事实记忆（L2）均为可选开关（默认关闭），**默认不做摘要式压缩、向量检索、并行扇出与层级编排**，以便清晰呈现「感知 → 推理 → 行动 → 观察」的通用循环。

| 通用概念 | 本项目落点 | 说明 |
|---|---|---|
| Host / Runtime | `agent/runner.py` + `agent/session.py` | 驱动最多 10 轮的循环，维护工作副本消息、分发工具、判断终止；会话存储以事务方式提交/回滚历史 |
| Augmented LLM | `agent/deepseek.py` + `agent/tools.py` + `agent/mcp_client.py` | OpenAI 兼容 Chat Completions，叠加内置天气工具与 MCP 工具 |
| Function Calling | `get_weather(city)` / MCP tools 转 function schema | `tool_calls` 决策由模型给出，宿主执行后回填 `role=tool` 消息 |
| MCP Host / Client / Server | `agent/mcp_client.py` | 常驻 stdio `MCPManager`；Host 内执行只读白名单过滤；`initialize` → `tools/list` → `tools/call` |
| 感知 / 规划 / 行动 / 观察 | `context` → `llm` → `tool:*` → 下一圈 `llm` | `kind=phase` 推动左侧回复卡状态机，`kind=span` 记录每步载荷；`context` 的 INPUT 为真实历史 + 当前 user |
| 执行轨迹 / 载荷 | `agent/trace.py` | 统一 `Event/Span` 模型；`payload.input` / `payload.output` 记录真实请求体与返回内容，超长截断至 8000 字符 |
| 流式输出 | `agent/server.py` (`POST /api/chat/stream`) | SSE 事件类型 `span / phase / delta / reasoning / reset / done / error`；`span` 按 `seq` upsert（工具与委派边界先 `active=true` 再同 `seq` 覆盖结果），子事件带 `agentId / parentSeq / depth / agentName` 隔离主回复气泡 |
| Trace / Span / Event 可视化 | `index.html` | 左侧多轮回执卡、右侧「执行流水 + 时间线 + Span 详情」按轮累加联动；可切换「全部轮次 / 只看本轮」与重放 |
| Token 用量与费用 | `agent/trace.py` + 底部控制条 | 真实 token 统计与按峰谷单价估算的人民币 `¥` 费用，底栏显示会话累计轮次 |
| 短期记忆 / 上下文工程 | `agent/session.py` | 已实现服务端内存会话（OpenAI `messages` 数组为唯一真源），按 `session_id` 续接历史；可选 `SESSION_TRIM_ENABLED=enabled` 按整轮淘汰并对超长 `tool` 结果做字段级截断，Context Span 同时给出裁剪预览 |
| 跨会话持久化（L1） | `agent/store.py` + `agent/session.py` | 可选 `SESSION_PERSISTENCE=enabled` 将会话镜像落盘至 SQLite（`messages` 与 `TurnRecord` 同事务写入，启动时全量加载），跨进程重启仍可凭 `session_id` 续接；前端 `localStorage` 保存 `session_id`，不改 SSE 契约（详见 `tech-design/session-persistence.md`） |
| 子智能体 / 上下文隔离（L1） | `agent/subagent.py` + `delegate_task` | 主 Agent 通过元工具串行委派 `doc_reader / weather_analyst / web_researcher`；子 Agent 持有独立 `[system, user]` 上下文、独立系统提示与工具白名单，仅回传摘要并闭合 `tool_call_id`，不污染主 `SessionStore`；`depth` 上限 1 |
| 角色语气预设（配置层 / 提示词模板） | `agent/presets.py` + `agent/runner.py` | 6 项人工预置语气模板按 `tone_id` 显式选择；每轮在请求工作副本前置注入 `system`，`commit` 前剥离，不写入 `SessionStore.messages`；仅作用主 Agent，前端切换即 reset 会话（详见 `tech-design/tone-presets.md`，**非长期记忆**） |
| 长期记忆（L2 事实记忆） | `agent/memory.py` + `agent/store.py` + `agent/runner.py` | **已实现**（默认关闭，`MEMORY_ENABLED=enabled` 开启）：`memories` 表独立存活于 L1 会话回收之外（`source_session` 无外键）；每轮本地 FTS5 trigram + LIKE + 置顶混合召回与规则打分，包装为临时 `system` 注入并在 `commit` 前按前缀长度剥离；`user` 与 `context` 间发 `node=memory:recall, kind=memory` 单帧 Span（0 模型 token）；`commit` 成功后异步调用非流式模型抽取事实并经过去重/长度/类别/置顶保护与写锁落库，抽取费用记 `memory_meta` 独立暴露（详见 `tech-design/fact-memory.md`） |
| 语义向量检索（L4）/ 摘要式压缩与卸载（L3） | **未实现** | L2 当前使用 SQLite 词法检索（FTS5 + LIKE）而非 Embedding 向量相似度；长历史仍采用按轮裁剪与字段级截断而非模型摘要续写；演进边界见 `tech-design/fact-memory.md` |
| Plan-and-Execute / Reflection / 并行 Fan-out / Handoff / A2A | **未实现** | 当前为 ReAct 变体（多轮对话 + 工具调用 + L1 串行委派），见 `tech-design/subagent.md` L2–L4 |

---

## 5. 参考资料

1. Anthropic Engineering — *Building effective agents* (2024-12)：https://www.anthropic.com/research/building-effective-agents
2. Yao et al. — *ReAct: Synergizing Reasoning and Acting in Language Models* (2022)：https://arxiv.org/pdf/2210.03629
3. MCP 规范 — Architecture（客户端-宿主-服务器、能力协商）：https://modelcontextprotocol.info/zh-cn/specification/draft/architecture
4. OpenTelemetry — GenAI Agent & Framework Spans 语义约定：https://opentelemetry.org.cn/docs/specs/semconv/gen-ai/gen-ai-agent-spans
5. OpenTelemetry Blog — *Inside the LLM Call: GenAI Observability with OpenTelemetry*：https://opentelemetry.io/blog/2026/genai-observability/
6. Stanford CS329Z Lecture 1 综述 — *Understanding AI Agents: Architecture, Capabilities, and Systemic Risks*：https://research.deepvalues.ai/insights/2026-11-17-foundations-of-agentic-systems
7. Agent 设计模式（ReAct / Plan-and-Execute / Reflexion / 可观测性）：https://docs.ifdog.com/llm-ecosystem/04-agent/agent-patterns
8. Agent Patterns Documentation（9 种模式实现）：https://agent-patterns.readthedocs.io/
9. AI Agents Reference Notes（记忆、MCP、A2A、多智能体）：http://arai.dev/AI/AI-Agents
