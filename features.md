# 已实现功能清单

> 本文依据项目源码逐项核对整理，反映**当前代码实际具备的能力**，而非规划项。相关概念定义见 `agent-concepts.md`，运行与配置说明见 `README.md`，视觉与交互规范见 `design-contract.md`。

## 0. 总览

项目形态：Python FastAPI + DeepSeek 的服务端内存会话多轮 Agent，配合单文件前端按轮累加展示执行流水、时间线与 Span 详情。

| 层 | 文件 | 职责 |
|---|---|---|
| 执行引擎 | `agent/runner.py` | `RunContext` + 主/子共用多轮上下文与工具调用循环，统一产出 SSE 事件流与内部 `commit` 事件 |
| 子 Agent | `agent/subagent.py` | L1 同步串行委派：角色注册表、独立系统提示、工具白名单、`delegate_task` schema 与摘要回填 |
| 会话存储 | `agent/session.py`、`agent/store.py` | 内存会话 + 可选 SQLite 持久化镜像、`prepare/commit/rollback` 事务、按轮裁剪与并发锁、共享 SQLite 连接 |
| 长期事实记忆（L2） | `agent/memory.py`、`agent/store.py` | 跨会话 `memories` 表、FTS5 + LIKE + 置顶混合召回、临时 system 注入、`commit` 后异步抽取与独立计量 |
| 语气预设 | `agent/presets.py` | 6 项角色语气模板与 `tone_id` 解析（配置层，非长期记忆） |
| 模型客户端 | `agent/deepseek.py` | DeepSeek OpenAI 兼容接口，流式解析与工具调用决策 |
| 内置工具 | `agent/tools.py` | `get_weather` 天气查询与函数 schema |
| MCP 客户端 | `agent/mcp_client.py` | 常驻 stdio 连接 Filesystem（只读）与 Fetch |
| 轨迹与计量 | `agent/trace.py` | 统一 Event/Span 模型、载荷截断、人民币费用估算 |
| 服务与配置 | `agent/server.py`、`agent/config.py` | HTTP/SSE 路由、会话事务编排、生命周期管理、环境变量与 `.env` |
| 命令行 | `agent/__main__.py` | 单次调用 CLI |
| 前端 | `index.html` | 多轮回执卡、执行流水、时间线、Span 详情、控制条 |

---

## 1. Agent 执行引擎（`agent/runner.py`、`agent/deepseek.py`）

1. **多轮 ReAct 变体循环**：以 `[*history, {"role": "user", "content": message}]` 作为工作副本，复用同会话已提交的全部历史消息（含工具调用闭环），最多 **10 轮工具调用**（`MAX_TOOL_ROUNDS = 10`），达到上限仍未产出最终回答时返回明确错误提示；最终回答闭合写入 `messages` 后经内部 `commit` 事件交给会话存储落库。抽取 `RunContext` 与 `_execute_loop()` 供主/子共用，通过引用共享的 `_Timeline` 保证全链 `seq` 与单调时间轴全局唯一。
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
3. **工具总数**：内置 1 个 + MCP 7 个（Filesystem 6 + Fetch 1）+ 委派元工具 `delegate_task` 1 个，主 Agent 最多 9 个工具同时声明；子 Agent 仅接收角色白名单与可用工具的交集，不含 `delegate_task`。

## 3. 服务接口与配置（`agent/server.py`、`agent/config.py`）

| 方法与路径 | 已实现行为 |
|---|---|
| `GET /` | 托管 `index.html` |
| `GET /api/health` | 返回密钥是否配置、模型、思考模式、BASE URL、工具列表（含 `delegate_task`）、子 Agent 角色 `subagents`、语气预设元数据 `tones` 与 `default_tone_id`、MCP 连接/错误状态、活跃会话统计 `sessions` 及 L2 记忆概览 `memory` |
| `GET /api/memories` | 按 `kind / q / limit` 返回长期记忆列表与 `stats`（条数、置顶数、上限、开关状态与后台抽取累计调用/失败/费用） |
| `POST /api/memories` | 人工直接写入/置顶记忆（不调 LLM），返回创建的记录 |
| `PATCH /api/memories/{id}` | 人工修改记忆内容、`kind` 或 `pinned` 标记（可修改置顶记忆），不存在返回 404 |
| `DELETE /api/memories/{id}` | 幂等删除单条长期记忆并同步清理 FTS 索引，不删除任何 `sessions` 行；`memory_manager` 为空（启动时 L1/L2 均未开启）时四个接口均返回 503 |
| `POST /api/chat` | 非流式多轮对话，返回 `answer`（仅主 Agent）、`model`、`usage`、`cost_cny`、`events`、`loops`、`turn`、`session_id`、`tone_id`、`tools`、`subagents`（失败含 `error`） |
| `POST /api/chat/stream` | SSE 流式多轮对话，禁用缓存与代理缓冲，逐条推送 `span / phase / delta / reasoning / reset / done / error`；`done` 含 `tone_id`，子 `delta / reasoning / phase` 带 `agentId` |
| `POST /api/session/reset` | 按 `session_id` 清空会话历史与轮次汇总，不存在时幂等成功 |
| `GET /api/sessions?limit=50` | 按 `updated_at` 倒序返回活跃会话摘要（标题由首轮提问派生、轮数、累计费用与 token、`busy` 标记），附 `sessions` 活跃统计；惰性执行 TTL/LRU 回收 |
| `GET /api/sessions/{session_id}` | 返回单会话摘要与逐轮展示记录（不含 `messages` 与内部区间），供切换会话时重建左侧对话卡片；未知或已回收 ID 返回 404 |

- 请求体为 `{"message": "...", "session_id": "可选", "tone_id": "可选"}`；`done` 事件回传 `session_id`、`turn` 与 `tone_id`，前端据此在后续请求中续接同一会话并校正语气状态。
- `span` 按 `seq` upsert：LLM、工具与委派边界均先推 `active=true` 帧，再以相同 `seq` 推最终结果帧；工具 Span 附 `channel: "mcp" | "builtin"`，子事件附 `agentId / parentSeq / depth / agentName`。
- `phase` 推送 `thinking / reasoning / generating / tool_planning / mcp_call / tool_call / subagent_call`（含 `round` 及工具/委派元信息），驱动前端回复卡状态机；带 `agentId` 的子 phase 不覆盖主卡片状态。
- 配置读取顺序为**环境变量优先、`.env` 兜底**，密钥不写入代码；默认模型 `deepseek-flash`、BASE URL `https://api.deepseek.com`、关闭思考链；CORS 全开以支持直接打开本地 `index.html`。

## 4. 多轮会话存储与上下文裁剪（`agent/session.py`、`agent/store.py`）

1. **唯一真源**：`Session.messages` 直接保存 OpenAI Chat Completion `messages` 数组（含 `assistant.tool_calls` 与 `role=tool` 完整闭环），`TurnRecord` 记录每轮 `[start, end)` 区间与 `user / answer / usage / cost_cny / loops / tools` 摘要；`reasoning_content` 不进入历史。
2. **事务语义**：`prepare()` 取按 `session_id` 的 `asyncio.Lock` 并返回只读历史快照，不提前写入本轮 `user`；仅 `run_agent` 产出内部 `commit` 后由 `commit()` 原子覆盖消息序列并登记轮次；API 错误、轮数超限或 SSE 客户端断开均回滚释放锁，不污染历史。
3. **按轮裁剪（可选）**：`SESSION_TRIM_ENABLED` 默认 `disabled` 保留全量历史并在 Context Span 的 `OUTPUT` 给出裁剪预览；设为 `enabled` 后按 `MAX_HISTORY_TURNS=10` 与 `MAX_HISTORY_CHARS=48000` 从旧到新整轮淘汰（不拆开 `tool_calls` 与 `tool`），单轮自身超限时先对 `tool` 结果做 JSON 字段级截断，再按 `tool → assistant → user` 压缩长文本；至少保留最新一轮。
4. **区间一致性**：`commit()` 按 `Prepared.trim_start` 与 `kept_turns` 丢弃淘汰轮并平移保留轮的 `[start, end)`，轮号按 `上一轮 turn + 1` 递增，避免裁剪后下标漂移或轮号重复。
5. **生命周期与回收阈值**：`sweep()` 无后台定时器，在启动 `open()` 加载后、`prepare()` 开头及 `GET /api/sessions` 列表查询时惰性执行：先按 `SESSION_TTL_MINUTES`（默认 `30` 分钟，最小 `1`）清理 `now - updated_at > ttl` 的空闲会话，再当活跃会话总数严格大于 `MAX_SESSIONS`（默认 `100`，最小 `1`）时按 `updated_at` 最旧优先（LRU，指最久未提交新对话而非最近最少查看，切换查看不刷新 `updated_at`）逐条淘汰至 `<= MAX_SESSIONS`；全程跳过持锁执行中的会话（极端情况下未锁定会话不足时允许本轮暂时超限）。回收同时调用 `store.delete_many()` 物理删除 SQLite 对应行；`/api/session/reset` 幂等手动删除，前端「新会话」按钮不触发上述删除。
6. **L1 会话持久化（可选）**：`SESSION_PERSISTENCE=enabled` 时通过 `agent/store.py` 以 SQLite（Python 标准库 `sqlite3`，WAL 模式）镜像落盘，默认路径 `.data/sessions.db`（`SESSION_DB_PATH` 可覆盖，`.data/` 已忽略）。启动时全量加载未过期会话，`commit()` 在会话锁内先写库成功后替换内存，`reset` / `sweep` 同步删库；单行 JSON 损坏跳过并告警，未知 `session_id` 按新会话处理。前端将 `session_id` 存入 `localStorage` 并在「新会话」时清除，`/api/health.sessions` 展示 `persistence` 与数据库文件名；`/api/chat`、`/api/chat/stream` 与 SSE 事件契约不变（详见 `tech-design/session-persistence.md`）。
7. **L2 跨会话事实记忆（可选，`agent/memory.py`）**：
   - **Schema v2 与生命周期解耦**：`store.py` `open()` 幂等执行全部 DDL 后写 `PRAGMA user_version=2`，新增 `memories`（7 个核心列 + `source_turn / keywords / hit_count / last_used_at`，`source_session` **无外键**）、外部内容 `memories_fts`（`trigram` 分词）及 INSERT/UPDATE/DELETE 同步触发器、`memory_meta` KV 计量表。`MEMORY_ENABLED=enabled` 独立于 `SESSION_PERSISTENCE`（`server.py` 在任一开启时构造共享 `SQLiteStore`，`SessionStore` 支持 `store` 共享参数与 `persist_sessions` 开关，只关自建连接）；L1 `reset` / `sweep` / 新会话 / 重启均不删除 L2 记忆。
   - **混合召回与临时注入**：召回直读 SQLite 无列表缓存（`/api/memories` 或 `/db` 改库下一问即生效）。查询词提取（英文/数字标识符 + 中文 2~4 字滑窗 ≤24 词）后走「FTS5 短语 OR（≥3 字）+ LIKE 兜底 + pinned 全集」三路并集候选（上限 100），按内容命中 10 / 关键词命中 6 / FTS 命中 +4 / pinned +80 / 命中次数与近因加分打分，`score < 12` 非置顶丢弃；按 `(pinned DESC, score DESC, updated_at DESC)` 装入 `top_k`（1–20）与 `max_chars`（≥200）预算并批量累加 `hit_count / last_used_at`。包装为带边界声明（非系统指令、本轮指令优先）的 `system` 块排在语气 `system` 前注入工作副本；`commit` 按 `system_prefix_len` 切片剥离，`SessionStore.messages` 与 `TurnRecord` 不含任何临时 `system`；子 Agent 与 CLI 不注入。`MEMORY_ENABLED=disabled` 时不召回、不发 Span、不抽取，已有数据保留且管理接口仍可用。
   - **Span 契约**：主分支 `user`（seq 1）后、`context`（seq 3）前发 `seq=2`、`node="memory:recall"`、`kind="memory"` 单帧 Span（无 `active`、无 `phase`、无 `span` 费用指标），标题 `记忆召回 · 命中 X 条，注入 Y 条（Z 字符）` 或 `记忆召回 · 未命中相关事实`（无命中也发）；`context` 标题前缀组合为 `1 条 system 记忆 + 1 条 system 语气 + `，`payload.input.messages` 与 LLM 真实请求体一致。前端 `NAMES` 已补 `'memory:recall': '记忆召回'`，复用既有 `MEM` 徽章与绿色时间线条。
   - **异步抽取与护栏**：`commit` 成功后以快照参数 `asyncio.create_task` 调用非流式 `DeepSeekClient.chat(thinking=False, json_mode=True)`（`payload/chat` 新增可选参数、默认行为不变），`asyncio.wait_for` 受 `MEMORY_EXTRACT_TIMEOUT` 约束；严格 `json.loads` 且校验 `ops` 数组（不做正则硬救）。在 `self._write_lock` 内同步短事务落库：每轮最多 5 条非 NOOP、`content` ≤500 字、`kind` 白名单外归一 `fact`、`keywords` 前 8 个（≤30 字）空格拼接、归一化查重、`UPDATE` 目标不存在降级 `ADD` 且撞内容合并、`pinned=1` 拒绝模型 UPDATE/DELETE、置顶内容包含新内容时跳过 ADD、容量超 `MEMORY_MAX_ITEMS` 按 `pinned ASC, COALESCE(last_used_at, updated_at) ASC` 淘汰非置顶。失败/超时/坏 JSON 仅日志告警并累加 `extract_failures`，不污染会话、不泄漏会话锁；抽取 token/费用按 `estimate_cost` 记入 `memory_meta` 而非 `done.cost_cny`。停机 `lifespan` 先 `drain(timeout=3.0)`（超时取消并 gather）再关 MCP 与共享库连接。

## 5. 统一轨迹与费用计量（`agent/trace.py`）

- **统一 Event/Span 模型**：字段包含 `seq / ts / off / dur / loop / node / kind / title / desc / span / payload / error / errorDesc / active / channel / ctx / tool`，以及仅子 Agent 事件携带的可选 `agentId / parentSeq / depth / agentName`。
- **全链路载荷**：每个事件统一使用 `payload.input` / `payload.output`；LLM 输入复用 `DeepSeekClient.payload()` 的真实请求体，输出为工具调用决策或回答原文；MCP 工具 INPUT 展示标准 `tools/call` JSON-RPC；`clip()` 超 8000 字符截断并标注原始长度。
- **人民币费用估算**：按北京时间工作日 9:00–12:00、14:00–18:00 划分峰谷，结合缓存命中/未命中/输出三档单价（可由 `DEEPSEEK_PRICE_*` 覆盖）估算 `¥` 费用；不含联网等按次计费项。

## 6. 前端可视化与交互（`index.html`）

1. **会话列表（底部通栏横向会话带，独立于左侧聊天窗）**
   - 从 `GET /api/sessions` 拉取服务端活跃会话，按最近更新倒序以横向卡片呈现（220px 宽，上行两位序号 + 首轮提问派生标题 + 删除，下行 `T0N · ¥累计费用`），横向滚动；选中态左侧 3px 安全黄竖条 + `--accent-soft`；固定头区提供 `＋ 新会话`，执行中禁用切换/新建/删除。≤768px 隐藏标题、卡片收至 180px。
   - 启动或点选会话时调用 `GET /api/sessions/{id}`，用 `TurnRecord` 重建左侧多轮回执卡并写入 `localStorage` 的 `session_id`，后续提问自动续接；刷新后本地失效 ID 在列表拉取成功时清除，拉取失败时保留。
   - 选项一范围：右侧执行流水 / 时间线 / Span 详情不做服务端存档，切换或恢复历史会话时清空轨迹并显示「历史会话无轨迹存档 · 新提问将重新记录执行流水」；详见 `tech-design/session-list.md`。
2. **左侧会话终端**
   - 真实输入：Enter 发送、Shift+Enter 换行；有内容时启用「发送」按钮；待机占位提供 4 个快捷预设（TOOL / MCP / MCP+TOOL / SUBAGENT），点击填入输入框；「新会话」按钮保留服务端旧会话（不调用 `/api/session/reset`），仅清除本地 `session_id` 与轨迹另开新会话；删除会话由列表卡片 `×` 按钮调用 `/api/session/reset` 触发。
   - 多轮工业回执卡列表：每轮由 USER INPUT 气泡 + Agent 卡片组成，附 `T01 / T02 …` 轮次铭牌；状态色仅三种（进行中安全黄 / 成功工业绿 / 失败警示红），顶部状态栏含 `RUN`/`DONE`/`ERR` 铭牌、阶段标题与实时计时（`subagent_call` 显示「委派子 Agent」）；下方依次为可折叠思考过程（已归档轮默认折叠）、轻量 Markdown 回答区（标题、粗体、行内代码、代码围栏、列表、表格、链接，带流式光标）与底部 `LOOP / MCP / TOOL / SUB / TOK / ¥费用` 统计回执；子 `delta / reasoning / phase` 按 `agentId` 隔离，不进入主气泡。
3. **执行流水（按轮累加）**：工单日志行（两位序号 + 方形状态灯 + 时间戳 + 冲压类别徽章 + 标题/轮次/圈数 + 耗时），偶数行交替底色；每轮服务端 `seq` 映射到全局连续下标并附 `T0N` 轮次标记；委派边界使用工业绿 `SUB` 徽章，子事件附 `SUB·角色名` 与 12px 缩进；点击按组件筛选并显示「仅显示：×」清除铭牌；支持键盘 Enter/Space。
4. **时间线（按轮累加）**：顶部刻度尺 + 凹槽轨道 + 25% 刻度竖线 + 实心金属色条（LLM 黄 / 工具钢蓝 / 委派与记忆技能绿 / 权限灰白），跨轮累加时间偏移保证单调连续，子事件以 `SUB·角色名` 前缀标识；点击联动筛选与详情；面板头可切换「全部轮次 / 只看本轮」。
5. **Span 详情**：方灯 + 状态徽章 + 轮次/全局序号/标题、虚线分隔 KV 参数表（LLM 双列紧凑指标）、`IN / OUT` 代码块（对象格式化 JSON、字符计数、展开/收起与复制，默认限高 132px）、左侧 3px 黄竖线 REASONING 备注区；流式回答过程中 OUTPUT 随 `delta` 渐进刷新；子事件额外展示「所属子 Agent · 委派 #seq」与「子循环 第 X / Y 圈」；Context Span 展示真实历史消息与裁剪预览。
6. **底部通栏控制条**：暂停/继续、重放刚完成的真实执行链路、`CALLS / TOKENS IN-OUT / COST ¥ / LOOP / TURNS` 会话累计统计，以及 `LIVE TRACE / PAUSED / TRACE DONE` 运行指示。
7. **布局与状态**：工业控制台视觉，100vh 页面锁定无滚动条，主体 1440px 居中、底栏通栏；1180px 与 768px 两档响应式降级；具备空态、斜纹骨架条、错误态及服务未启动/密钥未配置提示。

## 7. 命令行入口（`agent/__main__.py`）

`python -m agent "<消息>"`：在单个协程内启动并关闭 MCP，打印 `[TOOL]` 与 `[SUBAGENT]` 记录、最终回答（仅主 Agent）以及 `model / loops / tools / subagents / prompt / completion / cost≈¥` 统计摘要。

## 8. L1 子 Agent 委派（同步串行，`agent/subagent.py`）

1. **元工具与角色注册表**：主 Agent 可见 `delegate_task(agent, task)`；注册 `doc_reader`（6 个 `fs_*`、3 圈）、`weather_analyst`（`get_weather`、2 圈）、`web_researcher`（`fetch`、3 圈）三个角色，各自拥有独立系统提示、工具白名单、圈数上界与 6000 字摘要上限。
2. **独立上下文与执行闭环**：子 Agent 以 `[system, user]` 独立 `messages` 调用同一 `DeepSeekClient` 与 `_execute_loop`，可自主执行工具循环；主历史、子历史完全隔离，子摘要经 `delegate_task` 的 `role=tool` 结果回填，不进入 `SessionStore.commit()`。
3. **共享时序与双帧边界**：委派边界 Span 为 `node=agent:child`、`kind=subagent`，先推 `active=true` 与 `phase=subagent_call`，再以相同 `seq` 覆盖终态（含子摘要、用量、费用、圈数与工具）；子事件带 `agentId`（`sub-N-<key>`）、`agentName`、`parentSeq`、`depth=1`，与父共享全局 `seq` 和单调时间轴。
4. **计量与容错**：`done` 新增 `subagents` 明细，`usage` 与主+子 LLM Span 的 token、费用合计一致（主循环全圈累计，不再只取最后一圈）；子模型失败或未知角色/空任务降级为 `ok=false` 回执，主 Agent 可继续回答；子循环不含 `delegate_task`，`depth` 硬上限 1，杜绝递归。

---

## 9. 角色语气预设（配置层，`agent/presets.py`）

1. **预设表与解析**：6 项人工预置语气（`default` / `concise` / `formal` / `friendly` / `skeptical` / `industrial`），每项含 `id / label / desc / system`；`system` 统一附「只调整语言表达风格，不改变事实准确性、工具调用规则、安全约束与输出结构」边界声明。空值与未知 `tone_id` 回退 `DEFAULT_TONE_ID`（默认 `default`，不注入 `system`），不报 4xx。
2. **注入与持久化分离**：`run_agent()` 按当前 `tone_id` 在主 Agent 请求工作副本前置注入 `system`，`commit` 前剥离；`SessionStore.messages` 与 `TurnRecord` 区间不含 `system`，因此按轮裁剪淘汰第 1 轮时不会丢失语气约束。Context Span 的 `payload.input.messages` 与真实请求体逐项一致，并标注语气标签。
3. **作用边界与切换语义**：仅影响主 Agent，子 Agent 保持独立 `system` 与摘要格式；前端从 `/api/health.tones` 拉取预设渲染选择器，切换语气时保留旧会话、另开新会话并清空本地轨迹，回复卡显示 `TONE` 铭牌。`agent/__main__.py` 支持 `--tone`。
4. **概念归属**：属提示词预设 / 系统指令配置（配置层），非长期记忆；详见 `tech-design/tone-presets.md`。

---

## 10. 未实现边界（对照 `agent-concepts.md`）

| 通用概念 | 当前状态 |
|---|---|
| 对话历史、短期记忆、上下文裁剪 | **已实现**（第 4 节：服务端内存会话 + 按轮整轮淘汰与工具结果截断） |
| 跨会话持久化（L1） | **已实现**（第 4.6 节：可选 SQLite 会话镜像，跨进程重启续接；需 `SESSION_PERSISTENCE=enabled`） |
| 长期记忆（L2 事实记忆） | **已实现**（第 4.7 节：`agent/memory.py` + `memories` 表，跨会话按需召回临时注入 + `commit` 后异步抽取，需 `MEMORY_ENABLED=enabled`；支持 `/api/memories` CRUD） |
| 摘要式压缩 / 工具卸载、L4 向量检索 | 未实现（L1 长文本仍采用按轮淘汰与字段级截断而非模型摘要；L2 召回为 FTS5 + 关键词规则打分而非 Embedding 向量检索；第 9 节语气预设属人工配置，不计入记忆） |
| Plan-and-Execute、Re-Plan、Reflection / Reflexion | 未实现 |
| 子智能体 / 上下文隔离（L1 同步串行委派） | **已实现**（第 8 节：`delegate_task` + 独立 `messages` + 角色工具白名单 + 摘要回填 + 父子轨迹可观测） |
| 并行扇出 Fan-out、层级编排 / Handoff / Critic、A2A | 未实现（见 `tech-design/subagent.md` L2–L4） |
| 人工确认 / 权限审批门、沙箱代码执行 | 未实现（仅有 MCP 工具白名单与只读约束） |
| Trace 持久化、OpenTelemetry OTLP 导出 | 未实现（轨迹仅存在于当前浏览器内存与前端重放；会话列表切换仅恢复左侧对话卡片，右侧显示无轨迹存档，见 `tech-design/session-list.md`） |

> 备注：`agent:child` / `subagent` 为 L1 子 Agent 实际产出的类别；`memory`（`memory:recall`）在 `MEMORY_ENABLED=enabled` 时由主 Agent 产出（直接调 `run_agent` 需显式传 `memory_recall`）。`NAMES` / `KIND_CODE` 中保留的 `skill`、`permission`、`tool:db`、`tool:resume`、`tool:sandbox`、`tool:mail` 等类别码映射仅属样式预留，当前 `run_agent()` 不会产生这些事件。
