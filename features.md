# 已实现功能清单

> 本文依据项目源码逐项核对整理，反映**当前代码实际具备的能力**，而非规划项。相关概念定义见 `agent-concepts.md`，运行与配置说明见 `README.md`，视觉与交互规范见 `design-contract.md`。

## 0. 总览

项目形态：Python FastAPI + DeepSeek 的服务端内存会话多轮 Agent，配合单文件前端按轮累加展示执行流水、时间线与 Span 详情。

| 层 | 文件 | 职责 |
|---|---|---|
| 执行引擎 | `agent/runner.py` | 多轮上下文 + 工具调用循环，统一产出 SSE 事件流与内部 `commit` 事件 |
| 会话存储 | `agent/session.py` | 内存会话、`prepare/commit/rollback` 事务、按轮裁剪与并发锁 |
| 模型客户端 | `agent/deepseek.py` | DeepSeek OpenAI 兼容接口，流式解析与工具调用决策 |
| 内置工具 | `agent/tools.py` | `get_weather` 天气查询与函数 schema |
| MCP 客户端 | `agent/mcp_client.py` | 常驻 stdio 连接 Filesystem（只读）与 Fetch |
| 轨迹与计量 | `agent/trace.py` | 统一 Event/Span 模型、载荷截断、人民币费用估算 |
| 服务与配置 | `agent/server.py`、`agent/config.py` | HTTP/SSE 路由、会话事务编排、生命周期管理、环境变量与 `.env` |
| 命令行 | `agent/__main__.py` | 单次调用 CLI |
| 前端 | `index.html` | 多轮回执卡、执行流水、时间线、Span 详情、控制条 |

---

## 1. Agent 执行引擎（`agent/runner.py`、`agent/deepseek.py`）

1. **多轮 ReAct 变体循环**：以 `[*history, {"role": "user", "content": message}]` 作为工作副本，复用同会话已提交的全部历史消息（含工具调用闭环），最多 **5 轮工具调用**（`MAX_TOOL_ROUNDS = 5`），达到上限仍未产出最终回答时返回明确错误提示；最终回答闭合写入 `messages` 后经内部 `commit` 事件交给会话存储落库。
2. **DeepSeek 流式推理**：使用 OpenAI 兼容 Chat Completions 协议，`stream=True` 且 `stream_options.include_usage=True`；支持可选 `thinking` 思考链与 `reasoning_effort`，逐块解析 `delta.content`、`delta.reasoning_content`、按 `index` 分片拼接的 `tool_calls` 以及真实 `usage`。
3. **工具调用决策与结果回填**：模型返回 `tool_calls` 时追加 `assistant` 消息，逐条执行工具并追加 `role=tool` 结果，再进入下一圈推理；工具决策轮若输出前导文本，会推送 `reset` 清空会话气泡，避免与最终回答拼接。
4. **错误归集**：密钥缺失、HTTP 401/403/404、网络异常、响应格式异常均转换为中文 `DeepSeekError`，以 `error` 事件推送；`span` 中同步记录失败态与错误描述。
5. **单调递增时间轴**：`elapsed()` 保证相邻事件的时间偏移至少相差 1ms，避免时间线重叠。

## 2. 工具集与 MCP 集成（`agent/tools.py`、`agent/mcp_client.py`）

1. **内置天气工具 `get_weather(city)`**
   - Open-Meteo 地理编码 + 预报接口，免费无需密钥；WMO 天气现象代码转中文描述。
   - 返回实况（气温、体感、湿度、风速、天气现象、观测时间）与未来 3 天预报（天气、最高/最低温、降水概率）。
   - 同名地点优先取中国境内人口最多的城市；单次超时 `WEATHER_TIMEOUT = 10` 秒；失败返回结构化 `ok=false` 供模型兜底。
2. **常驻 stdio MCP 管理器**
   - 随 FastAPI `lifespan`（或 CLI 单 Task）完成 `initialize` + `tools/list` 并复用会话，请求内只发 `tools/call`；单次调用超时 `CALL_TIMEOUT_SECONDS = 30.0`，回填文本上限 `MAX_RESULT_CHARS = 12000`。
   - **Filesystem（只读白名单）**：仅暴露 `read_text_file`、`list_directory`、`directory_tree`、`search_files`、`get_file_info`、`list_allowed_directories` 共 6 个工具并加 `fs_` 前缀；`write_file` / `edit_file` / `move_file` 等写工具在发现阶段即被过滤；允许目录默认项目根目录，可由 `MCP_FS_ALLOWED_DIR` 指定。
   - **Fetch**：官方 `mcp_server_fetch`，保留 `fetch` 工具名并带 `--ignore-robots-txt`，抓取网页转 Markdown。
   - **握手元数据可观测**：记录协议版本、服务名/版本、启动耗时、暴露与过滤的工具清单及失败原因，推送 `node=tool:mcp` 事件并在 `/api/health` 展示。
3. **工具总数**：内置 1 个 + MCP 7 个（Filesystem 6 + Fetch 1），最多 8 个工具同时声明给模型。

## 3. 服务接口与配置（`agent/server.py`、`agent/config.py`）

| 方法与路径 | 已实现行为 |
|---|---|
| `GET /` | 托管 `index.html` |
| `GET /api/health` | 返回密钥是否配置、模型、思考模式、BASE URL、工具列表、MCP 连接/错误状态及活跃会话统计 `sessions` |
| `POST /api/chat` | 非流式多轮对话，返回 `answer`、`model`、`usage`、`cost_cny`、`events`、`loops`、`turn`、`session_id`、`tools`（失败含 `error`） |
| `POST /api/chat/stream` | SSE 流式多轮对话，禁用缓存与代理缓冲，逐条推送 `span / phase / delta / reasoning / reset / done / error` |
| `POST /api/session/reset` | 按 `session_id` 清空会话历史与轮次汇总，不存在时幂等成功 |

- 请求体为 `{"message": "...", "session_id": "可选"}`；`done` 事件回传 `session_id` 与 `turn`，前端据此在后续请求中续接同一会话。
- `span` 按 `seq` upsert：LLM 与工具均先推 `active=true` 帧，再以相同 `seq` 推最终结果帧；工具 Span 附 `channel: "mcp" | "builtin"`。
- `phase` 推送 `thinking / reasoning / generating / tool_planning / mcp_call / tool_call`（含 `round` 及工具元信息），驱动前端回复卡状态机。
- 配置读取顺序为**环境变量优先、`.env` 兜底**，密钥不写入代码；默认模型 `deepseek-flash`、BASE URL `https://api.deepseek.com`、关闭思考链；CORS 全开以支持直接打开本地 `index.html`。

## 4. 多轮会话存储与上下文裁剪（`agent/session.py`）

1. **唯一真源**：`Session.messages` 直接保存 OpenAI Chat Completion `messages` 数组（含 `assistant.tool_calls` 与 `role=tool` 完整闭环），`TurnRecord` 记录每轮 `[start, end)` 区间与 `user / answer / usage / cost_cny / loops / tools` 摘要；`reasoning_content` 不进入历史。
2. **事务语义**：`prepare()` 取按 `session_id` 的 `asyncio.Lock` 并返回只读历史快照，不提前写入本轮 `user`；仅 `run_agent` 产出内部 `commit` 后由 `commit()` 原子覆盖消息序列并登记轮次；API 错误、轮数超限或 SSE 客户端断开均回滚释放锁，不污染历史。
3. **按轮裁剪（可选）**：`SESSION_TRIM_ENABLED` 默认 `disabled` 保留全量历史并在 Context Span 的 `OUTPUT` 给出裁剪预览；设为 `enabled` 后按 `MAX_HISTORY_TURNS=10` 与 `MAX_HISTORY_CHARS=48000` 从旧到新整轮淘汰（不拆开 `tool_calls` 与 `tool`），单轮自身超限时先对 `tool` 结果做 JSON 字段级截断，再按 `tool → assistant → user` 压缩长文本；至少保留最新一轮。
4. **区间一致性**：`commit()` 按 `Prepared.trim_start` 与 `kept_turns` 丢弃淘汰轮并平移保留轮的 `[start, end)`，轮号按 `上一轮 turn + 1` 递增，避免裁剪后下标漂移或轮号重复。
5. **生命周期**：`prepare()` 时惰性执行空闲 TTL（`SESSION_TTL_MINUTES=30`）与 LRU 上限（`MAX_SESSIONS=100`）回收，跳过进行中的会话；`/api/session/reset` 幂等清空。

## 5. 统一轨迹与费用计量（`agent/trace.py`）

- **统一 Event/Span 模型**：字段包含 `seq / ts / off / dur / loop / node / kind / title / desc / span / payload / error / errorDesc / active / channel / ctx / tool`。
- **全链路载荷**：每个事件统一使用 `payload.input` / `payload.output`；LLM 输入复用 `DeepSeekClient.payload()` 的真实请求体，输出为工具调用决策或回答原文；MCP 工具 INPUT 展示标准 `tools/call` JSON-RPC；`clip()` 超 8000 字符截断并标注原始长度。
- **人民币费用估算**：按北京时间工作日 9:00–12:00、14:00–18:00 划分峰谷，结合缓存命中/未命中/输出三档单价（可由 `DEEPSEEK_PRICE_*` 覆盖）估算 `¥` 费用；不含联网等按次计费项。

## 6. 前端可视化与交互（`index.html`）

1. **左侧会话终端**
   - 真实输入：Enter 发送、Shift+Enter 换行；有内容时启用「发送」按钮；待机占位提供 3 个快捷预设（TOOL / MCP / MCP+TOOL 组合），点击填入输入框；「新会话」按钮调用 `/api/session/reset` 并清空本地轨迹。
   - 多轮工业回执卡列表：每轮由 USER INPUT 气泡 + Agent 卡片组成，附 `T01 / T02 …` 轮次铭牌；状态色仅三种（进行中安全黄 / 成功工业绿 / 失败警示红），顶部状态栏含 `RUN`/`DONE`/`ERR` 铭牌、阶段标题与实时计时；下方依次为可折叠思考过程（已归档轮默认折叠）、轻量 Markdown 回答区（标题、粗体、行内代码、代码围栏、列表、表格、链接，带流式光标）与底部 `LOOP / MCP / TOOL / TOK / ¥费用` 统计回执。
2. **执行流水（按轮累加）**：工单日志行（两位序号 + 方形状态灯 + 时间戳 + 冲压类别徽章 + 标题/轮次/圈数 + 耗时），偶数行交替底色；每轮服务端 `seq` 映射到全局连续下标并附 `T0N` 轮次标记；点击按组件筛选并显示「仅显示：×」清除铭牌；支持键盘 Enter/Space。
3. **时间线（按轮累加）**：顶部刻度尺 + 凹槽轨道 + 25% 刻度竖线 + 实心金属色条（LLM 黄 / 工具钢蓝 / 记忆技能绿 / 权限灰白），跨轮累加时间偏移保证单调连续，点击联动筛选与详情；面板头可切换「全部轮次 / 只看本轮」。
4. **Span 详情**：方灯 + 状态徽章 + 轮次/全局序号/标题、虚线分隔 KV 参数表（LLM 双列紧凑指标）、`IN / OUT` 代码块（对象格式化 JSON、字符计数、展开/收起与复制，默认限高 132px）、左侧 3px 黄竖线 REASONING 备注区；流式回答过程中 OUTPUT 随 `delta` 渐进刷新；Context Span 展示真实历史消息与裁剪预览。
5. **底部通栏控制条**：暂停/继续、重放刚完成的真实执行链路、`CALLS / TOKENS IN-OUT / COST ¥ / LOOP / TURNS` 会话累计统计，以及 `LIVE TRACE / PAUSED / TRACE DONE` 运行指示。
6. **布局与状态**：工业控制台视觉，100vh 页面锁定无滚动条，主体 1440px 居中、底栏通栏；1180px 与 768px 两档响应式降级；具备空态、斜纹骨架条、错误态及服务未启动/密钥未配置提示。

## 7. 命令行入口（`agent/__main__.py`）

`python -m agent "<消息>"`：在单个协程内启动并关闭 MCP，打印工具调用记录、最终回答以及 `model / loops / tools / prompt / completion / cost≈¥` 统计摘要。

---

## 8. 未实现边界（对照 `agent-concepts.md`）

| 通用概念 | 当前状态 |
|---|---|
| 对话历史、短期记忆、上下文裁剪 | **已实现**（第 4 节：服务端内存会话 + 按轮整轮淘汰与工具结果截断，进程重启后丢失） |
| 长期记忆、摘要式压缩 / 卸载、跨会话持久化 | 未实现（会话仅存于进程内存；长文本采用字段级截断而非模型摘要） |
| Plan-and-Execute、Re-Plan、Reflection / Reflexion | 未实现 |
| 多智能体、Subagent、Handoff、A2A | 未实现 |
| 人工确认 / 权限审批门、沙箱代码执行 | 未实现（仅有 MCP 工具白名单与只读约束） |
| Trace 持久化、OpenTelemetry OTLP 导出 | 未实现（轨迹仅存在于当前浏览器内存与前端重放） |

> 备注：`index.html` 的 `NAMES` / `KIND_CODE` 中保留了 `memory`、`skill`、`permission`、`tool:db`、`tool:resume`、`tool:sandbox`、`tool:mail` 等类别码映射，仅属样式预留；当前 `run_agent()` 不会产生这些事件。
