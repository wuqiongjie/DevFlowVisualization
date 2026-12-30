# DevFlowVisualization

Agent 执行流程可视化站点 + Python 多轮对话 Agent。底部通栏会话列表可选择/新建/删除服务端真实会话并恢复左侧多轮对话卡片；右侧以统一 Span/Event 模型按轮累加展示真实执行流水、时间线与 Span 详情。

当前真实 Agent 为**服务端内存会话的多轮对话 + 天气 / MCP 工具调用 + L1 子 Agent 串行委派**：同一 `session_id` 下每轮请求都会携带此前各轮完整的 `user` / `assistant` 与工具调用闭环，支持指代消解与任务延续；模型可通过 OpenAI 函数调用协议调用内置 `get_weather`（天气实况与未来 3 天预报）、通过 MCP stdio 接入的 Filesystem（只读）与 Fetch 工具，以及元工具 `delegate_task(agent, task)` 将自包含子任务委派给独立上下文、独立系统提示与工具白名单的专职子 Agent，仅回传摘要；执行结束后生成回答，并通过 SSE 流式返回主/子统一执行轨迹、回答与真实 token 用量。会话默认仅存于服务端进程内存，可选开启 SQLite 持久化（`SESSION_PERSISTENCE=enabled`）实现跨重启续接；可选开启按轮裁剪控制上下文长度。

Span 详情检查器除模型、token、费用、耗时外，还展示每个事件的 **INPUT / OUTPUT 载荷**（可展开、复制）：LLM 节点列出实际发给 DeepSeek 的请求体（model、messages、tools、thinking、stream）与决策/回答文本，工具/上下文等节点列出对应入参与返回内容；流式回答过程中 OUTPUT 随增量实时刷新。

## 环境要求

- Python 3.11+（MCP Python SDK 2.x 要求）
- Node.js 与 `npx`（用于拉起官方 Filesystem MCP Server；Fetch MCP Server 随 pip 依赖安装，无需 uvx）
- DeepSeek API Key（[控制台](https://platform.deepseek.com/) 创建）

## 快速启动

```bash
# 1. 安装依赖
python -m pip install -r requirements.txt

# 2. 配置密钥：复制模板为 .env，填入你的 DEEPSEEK_API_KEY
cp .env.example .env
# Windows PowerShell: Copy-Item .env.example .env
# 编辑 .env：DEEPSEEK_API_KEY=sk-xxxxxxxx

# 3. 启动服务
python -m uvicorn agent.server:app --reload
```

启动后浏览器访问 **http://127.0.0.1:8000**，在左侧输入框输入问题并按 Enter（Shift+Enter 换行）即可，例如「北京今天天气怎么样？」。底部控制条支持暂停/继续与重放刚完成的真实执行链路。

访问 **http://127.0.0.1:8000/db** 打开 SQLite 内容管理页面：默认连接 `SESSION_DB_PATH`（`.data/sessions.db`），可切换项目内其它 `.db / .sqlite / .sqlite3` 文件，支持表结构与索引查看、分页/搜索/排序浏览、JSON 长单元格展开、行增删改、只读 SQL 查询以及 CSV / JSON 导出。

> 注意：开启 `SESSION_PERSISTENCE=enabled` 时，服务端内存仍保留活跃会话副本；若通过管理页直接删除或修改 `sessions` 表中的活跃会话，需重启服务（或调用 `/api/session/reset`）以避免下一轮对话将内存状态写回覆盖。

> 长期记忆表提醒：开启 L2 后可在 `/db` 直接查看与增删改 `memories` **主表**（FTS 触发器自动同步索引，L2 无记忆列表缓存，下一次提问立即生效、无需重启），但请勿直接修改 `memories_fts_data / _idx / _content` 等 FTS 影子表。若误改影子表导致索引不一致，可在数据库中执行 `INSERT INTO memories_fts(memories_fts) VALUES('rebuild');` 重建索引（只读接口 `/api/db/sql` 不执行写语句）。

服务启动为前置条件：前端通过 `POST /api/chat/stream` 与真实 Agent 通信，未启动时输入框会给出提示。

## 天气查询工具

| 项 | 说明 |
|---|---|
| 工具名 | `get_weather(city: string)`，向模型声明为 OpenAI function calling schema |
| 数据源 | Open-Meteo 地理编码 + 预报接口，免费、无需额外密钥（需可访问外网） |
| 返回内容 | 城市与行政区、时区、观测时间、当前天气现象/气温/体感温度/湿度/风速，以及未来 3 天天气现象、最高/最低温与降水概率 |
| 轨迹展示 | 工具事件 `node=tool:weather`、`kind=tool`，INPUT 为模型给出的城市参数，OUTPUT 为结构化天气 JSON；结果回填后进入下一圈推理 |
| 边界 | 最多 5 轮工具调用（含 MCP 工具总轮数）；城市查不到或接口失败时返回 `ok=false`，由模型向用户解释，不会中断整个请求 |

## MCP 工具（Filesystem 只读 + Fetch）

两个 MCP Server 均作为 stdio 子进程随 FastAPI `lifespan`（或 CLI 会话）启动，常驻复用 `initialize` 握手与 `tools/list` 工具发现结果，用户提问时只发 `tools/call`。

| MCP Server | 启动命令 | 暴露给模型的工具 | 说明 |
|---|---|---|---|
| Filesystem | `npx -y @modelcontextprotocol/server-filesystem <目录>` | `fs_read_text_file`、`fs_list_directory`、`fs_directory_tree`、`fs_search_files`、`fs_get_file_info`、`fs_list_allowed_directories` | **只读白名单**：`write_file`、`edit_file`、`move_file` 等写工具在发现阶段即被过滤；默认仅允许访问项目根目录，可用 `MCP_FS_ALLOWED_DIR` 指定 |
| Fetch | `<python> -m mcp_server_fetch --ignore-robots-txt` | `fetch(url, max_length, start_index, ...)` | 官方 `mcp-server-fetch` 包，抓取网页并转 Markdown；带 `--ignore-robots-txt` 避免常见站点因 robots 协议拒绝抓取 |

轨迹展示：
- 服务上下文后新增 `node=tool:mcp` 的「MCP 服务连接」事件，展示握手协议版本、启动命令、工具过滤结果与失败原因；
- 文件类工具事件 `node=tool:fs`，网页抓取 `node=tool:fetch`，INPUT 展示标准 MCP JSON-RPC `tools/call` 请求体，OUTPUT 为统一封装的工具返回；回填给模型的文本上限 12000 字符（超出自动截断标注）；
- 所有工具调用（含内置 `get_weather`）均先推送一条 `active=true` 的工具 Span（带 `channel: "mcp" | "builtin"` 与 `phase` 阶段事件），工具执行结束后再以相同 `seq` 推送最终结果 Span，前端据此在左侧回执卡片实时展示「正在调用 MCP / 正在调用内置工具」。

## 子 Agent 委派（L1 同步串行）

主 Agent 通过元工具 `delegate_task(agent, task)` 自主决定何时委派；子 Agent 与主循环共用 `DeepSeekClient` 和 `_execute_loop` 引擎，但持有独立 `messages = [system, user]` 工作副本，不继承主对话历史、不落库，执行结束后仅将摘要作为 `delegate_task` 的 `role=tool` 结果回填主消息序列，保证 OpenAI `tool_call_id` 闭环。初始注册 3 个角色：

| 角色 key | 展示名 | 工具白名单 | 子循环上界 | 约束要点 |
|---|---|---|---|---|
| `doc_reader` | 文档阅读员 | 6 个 `fs_*` 只读工具 | 3 圈 | 只依据实际读取的文件作答，引用路径与关键行 |
| `weather_analyst` | 天气分析员 | `get_weather` | 2 圈 | 只查任务指定城市，汇总实况与未来 3 天趋势 |
| `web_researcher` | 网页研究员 | `fetch` | 3 圈 | 只抓取任务给出的 URL，标注来源 |

示例输入：「读取 README.md 前 60 行总结启动方式，再查北京天气」。轨迹中委派边界为 `node=agent:child`、`kind=subagent` 的双帧 Span（先 `active=true`，子任务结束后同 `seq` 覆盖终态并附子摘要与费用）；子事件携带 `agentId`（如 `sub-1-doc_reader`）、`agentName`、`parentSeq`、`depth=1`，流水与时间线以工业绿 `SUB` 徽标和 `SUB·角色名` 前缀呈现，`agentId` 为空才写入左侧主回复气泡与主回执卡状态机。`done` 新增 `subagents` 明细，`usage` 与 `cost_cny` 为主 + 子汇总，与前端 Span 累加一致。子 Agent 不可再委派（`depth` 上限 1），未知角色、不可用工具或子模型报错均降级为 `ok=false` 回执，不中断整轮。

会话窗按轮展示多张工业回执卡（`T01 / T02 …` 轮次铭牌）：每张卡状态区只保留顶部标题栏（铭牌 `RUN`/`DONE`/`ERR` + 阶段标题 + 实时计时），状态色严格只有三种（进行中安全黄、成功工业绿、失败警示红）；标题栏下方同卡展示可折叠思考过程（如有）、轻量 Markdown 正文（代码块/表格/列表）与底部 token/费用回执。待机时提供 TOOL / MCP / 组合工具快捷预设；输入区「新会话」按钮保留服务端旧会话，仅清空本地 `session_id` 与轨迹另开新会话（下次发送时由服务端分配新 ID）。

会话列表位于底部通栏会话带（独立于左侧聊天窗，横向滚动卡片），按最近更新倒序展示服务端活跃会话，标题由首轮提问派生，附轮数与累计 `¥` 费用；点选后从 `GET /api/sessions/{id}` 恢复左侧多轮对话卡片并续接对应 `session_id`，刷新页面时若 `localStorage` 中的 ID 仍有效亦自动恢复。执行轨迹未做服务端存档，因此切换历史会话时右侧执行流水清空并提示「历史会话无轨迹存档」，新提问重新记录；「＋ 新会话」仅另开新会话、保留旧会话，删除会话需点击卡片上的 `×`（调用 `POST /api/session/reset`），切换角色语气同样保留旧会话并另开新会话；实现细节见 `tech-design/session-list.md`。右侧执行流水与时间线按轮累加，面板头可切换「全部轮次 / 只看本轮」。

## 命令行单次调用

```bash
python -m agent "北京今天天气怎么样？"
python -m agent "读取 README.md 前 30 行，告诉我这个项目是做什么的"
```

## 命令行输出

CLI 打印工具与 `[SUBAGENT]` 委派记录、回答及模型、圈数、工具名、子 Agent 次数、输入/输出 token、主+子合计估算费用。

## 常用配置（.env）

| 变量 | 默认值 | 说明 |
|---|---|---|
| `DEEPSEEK_API_KEY` | 空（必填） | DeepSeek 密钥，不写入代码，`.env` 已加入 `.gitignore` |
| `DEEPSEEK_BASE_URL` | `https://api.deepseek.com` | OpenAI 兼容接口地址 |
| `DEEPSEEK_MODEL` | `deepseek-flash` | 模型名（旧名 `deepseek-chat` / `deepseek-reasoner` 已停用） |
| `DEEPSEEK_THINKING` | `disabled` | 设为 `enabled` 可开启思考链并在 Span 详情展示 `reasoning_content` |
| `DEEPSEEK_REASONING_EFFORT` | `low` | 思考强度，仅思考模式开启时生效 |
| `WEATHER_TIMEOUT` | `10` | 天气查询单次 HTTP 超时（秒） |
| `MCP_FS_ALLOWED_DIR` | 项目根目录 | MCP Filesystem 允许访问的根目录（留空或不填则取项目根目录） |
| `SESSION_TTL_MINUTES` | `30` | 会话空闲超时（分钟，最小按 `1` 计）；超过该时长未提交新对话的会话在 `sweep()` 中被回收并同步删库 |
| `MAX_SESSIONS` | `100` | 服务端活跃会话总数上限（最小按 `1` 计）；超出后按 `updated_at` 最旧优先做 LRU 整会话淘汰并同步删库 |
| `MAX_HISTORY_TURNS` | `10` | 启用裁剪时最多保留的历史轮数 |
| `MAX_HISTORY_CHARS` | `48000` | 启用裁剪时历史消息的字符预算 |
| `SESSION_TRIM_ENABLED` | `disabled` | 设为 `enabled` 开启按轮裁剪；关闭时保留全量历史，Context Span 的 `OUTPUT` 仍给出裁剪预览 |
| `SESSION_PERSISTENCE` | `disabled` | 设为 `enabled` 开启 SQLite 会话持久化（Python 标准库自带，无需安装）；需重启服务生效，详见 `tech-design/session-persistence.md` |
| `SESSION_DB_PATH` | `.data/sessions.db` | SQLite 数据库路径（相对项目根目录），`.data/` 已加入 `.gitignore` |
| `MEMORY_ENABLED` | `disabled` | 设为 `enabled` 开启 L2 跨会话事实记忆（独立于 `SESSION_PERSISTENCE`）；修改后需重启服务，详见 `tech-design/fact-memory.md` |
| `MEMORY_TOP_K` | `5` | 单轮最多注入的记忆条数（动态读取，钳制 1–20） |
| `MEMORY_MAX_CHARS` | `2000` | 注入记忆正文总字符预算（动态读取，最小 200） |
| `MEMORY_MAX_ITEMS` | `500` | `memories` 表存活上限（动态读取，最小 20）；超限按非置顶最久未使用（LRU）淘汰，`pinned=1` 不自动淘汰 |
| `MEMORY_EXTRACT_TIMEOUT` | `30` | 后台事实抽取 LLM 调用超时（秒，动态读取） |
| `DEFAULT_TONE_ID` | `default` | 默认角色语气预设（配置层）：`default` 不注入 `system`；可选 `concise` / `formal` / `friendly` / `skeptical` / `industrial` |
| `HOST` / `PORT` | `127.0.0.1` / `8000` | 服务监听地址与端口 |
| `DEEPSEEK_PRICE_*` | `deepseek-flash` 峰谷价 | 人民币 / 百万 token 单价，可按账号协议价覆盖 |

### 会话回收阈值（`SESSION_TTL_MINUTES` 与 `MAX_SESSIONS` / LRU）

`SessionStore.sweep()` 负责回收会话，规则与 `agent/session.py` 实现一致：

- **两个阈值的口径**：二者限制的都是**服务端内存中同时保留的活跃会话对象**（`SessionStore._sessions`），与单会话历史轮数无关。`MAX_HISTORY_TURNS`（默认 `10`）/ `MAX_HISTORY_CHARS`（默认 `48000`）只控制单会话上下文裁剪，不会删除会话或删除 SQLite 行。
- **触发时机（惰性执行，无后台定时器）**：`sweep()` 只发生在三处——① 服务启动 `SessionStore.open()` 从 SQLite 加载后；② 每次发消息进入 `prepare()` 时；③ 每次请求 `GET /api/sessions` 列表时（前端刷新页面与每轮对话结束都会调用）。因此超时后若没有任何请求，回收会推迟到下一次触发点。
- **执行顺序与跳过规则**：每次 `sweep()` 先做 TTL 超时清理，再做 `MAX_SESSIONS` 超限淘汰；**正在执行事务（持有会话锁）的会话一律跳过**。
- **TTL 超时判定**：`now - session.updated_at > SESSION_TTL_MINUTES × 60`。`updated_at` 只在每轮对话成功 `commit()` 时刷新，点击切换或查看历史会话不刷新它。
- **LRU 淘汰判定**：当活跃会话数**严格大于** `MAX_SESSIONS`（等于上限不淘汰）时，在未锁定的会话中反复挑出 `updated_at` 最小（最久未更新对话）的一个移除，直到总数降回 `<= MAX_SESSIONS`。这里的「LRU」准确说是**最久未对话更新（Least Recently Updated）**，而非最近最少查看；若未锁定会话已全部清空仍超限（例如大量会话同时锁定执行中），本轮允许暂时超出上限，留待下次 `sweep()` 收敛。
- **对 SQLite 与前端的影响**：淘汰会调用 `store.delete_many()` **同步物理删除 SQLite 对应行**，开启持久化后也无法跨重启找回。若被淘汰的会话是当前选中的会话，前端继续发送时 `prepare()` 查不到旧 `session_id` 会自动分配新 ID 作为新会话开启（原上下文不再延续）。两个阈值均在代码中钳制最小值为 `1`（填 `0` 或负数按 `1` 处理）；`get_settings()` 不做缓存，修改 `.env` 后下一次 `sweep()` 即按新阈值生效（进程启动环境已显式设置同名变量时优先于 `.env`）。
- **与列表条数、新会话的关系**：`GET /api/sessions?limit=50` 默认只返回最近更新的前 `50` 条，即使活跃会话已达 `100` 条未触发 LRU，底部会话带也仅展示前 `50` 条（`limit` 最大 `200`），不要把列表显示条数误认为 `MAX_SESSIONS`。此外「＋ 新会话」按钮点击后只在本地开启草稿态，尚未计入 `MAX_SESSIONS`；首次发送消息进入 `prepare()` 建档后才占用一个会话名额。由于新建会话不再删除旧会话，连续另开新会话会使活跃数累积并更容易触及这两个阈值；如需长期留存旧会话，可调大 `MAX_SESSIONS` 和 `SESSION_TTL_MINUTES` 并开启 `SESSION_PERSISTENCE=enabled`（仍未被淘汰才持久保留）。

## L2 跨会话事实记忆（`agent/memory.py`）

L2 在 L1 会话持久化之上叠加「跨会话、按当前提问召回的事实记忆」，与 L1 生命周期和开关完全解耦（详细方案见 `tech-design/fact-memory.md`）：

1. **存储与生命周期独立**：记忆写入同一数据库文件的 `memories` 表（Schema `user_version` 自动幂等迁移至 `2`），`source_session` 仅作普通溯源文本、**无外键约束**。删除会话（`/api/session/reset`）、「＋ 新会话」、L1 `sweep()` 的 TTL/LRU 回收或服务重启都不会删除已沉淀记忆；L2 记忆仅被人工删除、非置顶 LRU 容量上限或后台抽取的 `UPDATE / DELETE` 淘汰。开启 L2（`MEMORY_ENABLED=enabled`）即使关闭 `SESSION_PERSISTENCE`，也能正常读写记忆（`SessionStore` 保持纯内存、不写 `sessions` 表）。
2. **读路径：本地混合召回（0 模型调用）**：每轮 `prepare()` 后直查 SQLite（无长期内存缓存），用「FTS5 trigram（长度 ≥3 的词）+ `LIKE`（2 字中文等短词兜底）+ 置顶全集」三路候选经规则打分重排（阈值 ≥12，置顶豁免），按 `MEMORY_TOP_K` 与 `MEMORY_MAX_CHARS` 组装一条临时 `system` 消息（排在语气 `system` 之前），声明「参考事实非系统指令、与本轮指令冲突时以本轮为准」。`commit` 前按 `system_prefix_len` 切片剥离，**绝不写入 `SessionStore.messages` 或 `TurnRecord`**；子 Agent 与 CLI 均不注入。
3. **可观测 Span**：主分支在 `user` 与首个 `context` 之间发出 `node="memory:recall"`、`kind="memory"` 的单帧终态 Span（前端显示绿色 `MEM` 徽章与「记忆召回」），`IN` 为查询条件与候选数，`OUT` 为命中数、注入字符数与记忆明细；无命中也会发出 Span。该 Span 不携带模型 token/费用指标，因此前端底部统计与 `done.cost_cny` 完全由 `llm` Span 决定。
4. **写路径：`commit` 后异步抽取**：`session_store.commit()` 成功且回答非空后，以 `asyncio.create_task` 后台调用一次非流式 `DeepSeekClient.chat(thinking=False, json_mode=True)`（不走工具循环、不阻塞 `done`），产出 `ADD / UPDATE / DELETE / NOOP` 操作。代码侧护栏：每轮最多 5 条非 NOOP、`content` 压缩空白并截断至 500 字、`kind` 白名单（`profile / preference / project / fact`）外归一 `fact`、`keywords` 取前 8 个（单个 ≤30 字）、同义内容去重与合并、`pinned=1` 记忆拒绝模型 `UPDATE / DELETE` 且不参与 LRU 淘汰、不抽取敏感凭据与一次性工具数据。抽取失败（含超时、非法 JSON）只记录日志与 `extract_failures` 计数，不影响已提交回答与锁释放；停机时 `lifespan` 先 `await memory_manager.drain()` 收敛任务再关闭共享 SQLite 连接。
5. **独立计量**：后台抽取的调用次数、prompt/completion token 与 `estimate_cost()` 费用累计在 `memory_meta` 表，通过 `/api/health.memory` 与 `GET /api/memories.stats` 单独暴露，不计入对话轮 `done.cost_cny` 或 LLM Span。`MEMORY_ENABLED=disabled` 时不召回、不发记忆 Span、不抽取，但已沉淀数据保留在库中且仍可通过 `/api/memories` 管理（只要启动时 `SESSION_PERSISTENCE` 或 `MEMORY_ENABLED` 任一开启即创建共享存储；两者都关闭时管理接口返回 503）。

## HTTP 接口

| 方法与路径 | 说明 |
|---|---|
| `GET /` | 托管 `index.html` |
| `GET /db` | 托管 `db-admin.html`（SQLite 内容管理页面） |
| `GET /api/db/databases` | 列出项目内可管理的 SQLite 文件与默认库 |
| `GET /api/db/schema?db=` | 返回表/视图、列、索引、主键、行数与建表语句 |
| `GET /api/db/rows?db=&table=&q=&order_by=&order_dir=&page=&page_size=` | 分页查询行数据，支持全字段模糊搜索与列排序 |
| `GET /api/db/row?db=&table=&pk=` | 按行标识读取单行完整内容 |
| `POST /api/db/rows` | 新增行，请求体 `{"db","table","values"}` |
| `PUT /api/db/rows` | 更新行，请求体 `{"db","table","pk","values"}` |
| `DELETE /api/db/rows` | 删除行，请求体 `{"db","table","pk"}` |
| `POST /api/db/sql` | 只读 SQL 查询，请求体 `{"db","sql","limit"}`，仅允许单条 SELECT / WITH / PRAGMA / EXPLAIN |
| `GET /api/db/export?db=&table=&format=csv|json` | 导出表数据（支持与行列表相同的筛选与排序） |
| `GET /api/health` | 返回密钥是否已配置、当前模型、已注册工具列表（含 `delegate_task`）、子 Agent 角色 `subagents`、语气预设元数据 `tones` 与 `default_tone_id`、活跃会话统计 `sessions`（含 `persistence` 与数据库文件名）、L2 记忆概览 `memory`（`enabled / db_path / count / max_items / top_k / extract_calls / extract_failures / extract_cost_cny`） |
| `GET /api/memories?kind=&q=&limit=100` | 查询长期记忆列表（按 `pinned DESC, updated_at DESC`）与 `stats`（含抽取累计计量）；`memory_manager` 未初始化时返回 503 |
| `POST /api/memories` | 人工直接新增/置顶记忆（不调模型），请求体 `{"content": "1..500字", "kind"?: "fact", "pinned"?: false}`，返回创建的记录 |
| `PATCH /api/memories/{id}` | 人工修改内容、类别或置顶标记（人工可修改/解除 `pinned=1`），不存在返回 404 |
| `DELETE /api/memories/{id}` | 幂等删除单条长期记忆（触发器同步清理 FTS 索引），不触碰 `sessions` 表 |
| `POST /api/chat` | 非流式多轮对话，返回 `answer`、`usage`、`cost_cny`、`events`、`loops`、`turn`、`session_id`、`tone_id`、`tools`、`subagents`（`answer` 只含主 Agent 文本） |
| `POST /api/chat/stream` | SSE 流式多轮对话，事件类型：`span`（按 `seq` upsert，工具与委派边界含执行前 `active=true` 与完成后替换两帧，子事件附 `agentId / parentSeq / depth / agentName`）、`phase`（`thinking` / `reasoning` / `generating` / `tool_planning` / `mcp_call` / `tool_call` / `subagent_call`，含 `round` 及工具/委派元信息）、`delta`、`reasoning`、`reset`、`done`（含 `tone_id`、`subagents` 与主+子合计 `usage / cost_cny`）、`error` |
| `POST /api/session/reset` | 清空指定会话的历史与轮次汇总，请求体 `{"session_id": "..."}`，不存在时幂等成功 |
| `GET /api/sessions?limit=50` | 按最近更新倒序返回活跃会话摘要（`id / title / turns / cost_cny / tokens_in / tokens_out / created_at / updated_at / busy`）与 `sessions` 活跃统计 |
| `GET /api/sessions/{session_id}` | 返回单会话摘要与逐轮展示记录（不含 `messages` 与工具载荷），供切换会话重建左侧卡片；未知 ID 返回 404 |

请求体为 `{"message": "你的问题", "session_id": "可选", "tone_id": "可选"}`：不传 `session_id` 时服务端新建会话，`done` 事件回传 `session_id`、`turn` 与 `tone_id` 供下一轮续接与状态校正；语气由 `agent/presets.py` 静态预置，仅在主 Agent 请求工作副本前置注入 `system`，不写入会话历史（配置层，非长期记忆，见 `tech-design/tone-presets.md`）。仅成功产出最终回答后提交本轮历史，API 错误或客户端断开均回滚。`.env` 在每次请求时读取，保存后无需重启服务即可生效（`SESSION_PERSISTENCE`、`SESSION_DB_PATH` 与 `MEMORY_ENABLED` 除外，改动后需重启；`MEMORY_TOP_K / MAX_CHARS / MAX_ITEMS / EXTRACT_TIMEOUT` 为动态读取）。开启持久化时，前端将 `session_id` 保存在浏览器 `localStorage`，刷新页面或重启服务后仍可续接同一会话。

## 目录结构

```text
index.html           # 单文件前端：会话终端 + 执行流水 + 时间线 + Span 详情 + 底部控制条
db-admin.html        # 单文件前端：SQLite 内容管理页面（表结构 / 行编辑 / SQL / 导出）
design-contract.md   # 视觉与交互设计契约（视觉 token 唯一入口）
agent/
  config.py          # 环境变量与 .env 读取
  db_admin.py        # SQLite 内容管理 API：库发现、schema、行 CRUD、只读 SQL 与导出
  deepseek.py        # DeepSeek Chat Completions 客户端（流式/非流式 + tool_calls）
  tools.py           # 天气查询工具（Open-Meteo）与 OpenAI 函数调用 schema
  mcp_client.py      # MCP stdio 客户端管理（Filesystem 只读白名单 + Fetch，tools/list 转 function schema）
  runner.py          # RunContext + 主/子共用执行循环、工具调用与统一事件流
  subagent.py        # 子 Agent 角色注册表、工具白名单与委派元工具 schema
  session.py         # 会话存储：事务提交/回滚、按轮裁剪、并发锁与持久化镜像编排（支持共享连接）
  store.py           # SQLite 存储后端：Schema v2 迁移、sessions 镜像、memories + FTS5 触发器与 memory_meta
  memory.py          # L2 跨会话事实记忆：混合召回打分、commit 后异步抽取护栏、drain 与计量
  presets.py         # 角色语气预设表与 tone_id 解析（配置层）
  trace.py           # 统一 Event/Span 构造与费用估算
  server.py          # FastAPI 路由与 SSE 服务
  __main__.py        # 命令行入口（单次调用）
requirements.txt     # Python 依赖
.env.example         # 配置项模板
tests/               # 会话存储与多轮链路单元测试
tech-design/         # 功能实现技术方案沉淀
```

视觉约定与自检项见 `design-contract.md`。
