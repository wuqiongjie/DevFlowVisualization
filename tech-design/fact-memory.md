# L2 事实记忆升级技术方案（跨会话长期记忆）

> 状态：**已实现**（2026-12-30 落地；对应 `agent/memory.py`、`agent/store.py` Schema v2、`agent/runner.py`、`agent/server.py` 与 `tests/test_fact_memory.py`（18 项用例，含子 Agent 隔离与前端 DOM 桩校验）；`SESSION_PERSISTENCE=disabled` 下全量 92 项测试通过）。对应 `tech-design/session-persistence.md`（L1 会话持久化，已实现）第 10 节预留的演进方向：在 L1「单会话消息历史的持久化镜像」之上，叠加「跨会话、按需召回的事实记忆」。本方案不覆盖 L1 文档，L1 已实现的 `sessions` 表、`SessionStore` 事务与回收语义保持不变。
>
> **落地补充说明（与 §10 待评审项对应的实际取值）**：
> 1. 作用域采用全局单用户（不按 `tone_id` 隔离）；抽取采用每轮 `commit` 后自动抽取（未引入 `MEMORY_MODE` 枚举）；后台并发执行沿用 §6.3 的 `asyncio.create_task` + `self._tasks` 集合 + `_write_lock` 串行落库（§10.3 的单消费者 FIFO 队列未引入，保留为后续优化项）；CLI 与子 Agent 均不接入 L2；召回采用 FTS5 + LIKE 词法检索，向量检索留待后续档位。
> 2. `SessionStore.__init__` 除 `store` 外增加 `persist_sessions: bool = True`：当 L2 单独开启而 L1 关闭时，`server.py` 传 `persist_sessions=False`，使共享连接只服务 `memories` 表而 `SessionStore` 保持纯内存、不写 `sessions`；`SessionStore.close()` 仅关闭自建连接。
> 3. `SQLiteStore` 连接参数补充 `check_same_thread=False` 以兼容 FastAPI `TestClient` 门户线程与测试线程核查；`/api/health` 只读返回 `memory` 统计，连接未在 `lifespan` 打开时不隐式 `open()`，避免探针调用产生无归属连接泄漏。
> 4. `memory:recall` Span 的 `payload.output` 为结构化对象 `{"hit_count", "injected_count", "chars", "memories": [...]}`（`hit_count` 为通过阈值的总命中条数，`injected_count` 与 `len(memories)` 为预算内实际注入条数）。新增 `tests/frontend_memory_check.mjs` 驱动 DOM 桩验证前端 MEM 徽章、「记忆召回」筛选铭牌、详情与费用一致性。

## 1. 目标与范围

### 1.1 目标

1. **跨会话事实复用**：把对话中沉淀出的用户偏好、个人/项目背景与约束写入独立 `memories` 表，在新会话、重启服务后仍能按当前问题召回并注入上下文。
2. **记忆与 L1 生命周期解耦**：删除会话（`/api/session/reset`）、L1 TTL/LRU 回收（`sweep()`）或前端「新会话」均**不删除**已沉淀的长期记忆；L2 记忆只允许被自身规则（用户删除、LRU 容量上限、抽取 UPDATE/DELETE）淘汰。
3. **L2 不依赖 L1 开关**：`MEMORY_ENABLED=enabled` 即可独立工作，不要求 `SESSION_PERSISTENCE=enabled`（L1 关闭时 `SessionStore.commit()` 仍在内存执行，召回直接读 SQLite `memories` 表）。
4. **真实执行轨迹可观测**：每次召回在右侧产生 `kind="memory"`、`node="memory:recall"` 的 Span，INPUT/OUTPUT 展示查询条件、命中记忆、注入字符数；召回本身不调用模型，**0 LLM token、0 元模型费用**。
5. **事务解耦与失败隔离**：事实抽取在本轮 `session_store.commit()` 成功后以后台任务异步执行，不阻塞 `done` 推送；抽取超时/报错只记录日志与失败计数，不影响已提交回答、不污染 `SessionStore.messages`、不破坏 `tool_call_id` 闭环。
6. **可审计、可人工干预**：提供最小记忆管理 REST 接口，并天然兼容既有 `/db` SQLite 管理页直接查看与增删改。

### 1.2 非目标（留给后续档位）

- 不做 L3 对话摘要压缩与工具结果卸载（仍沿用现有按轮裁剪 + 字段级截断）。
- 不做 L4 向量检索 / Embedding 模型接入（避免引入外部向量库与额外模型依赖；先验证 SQLite 词法召回）。
- 不做多用户/多租户隔离（本地单用户工具，默认监听 `127.0.0.1`）。
- 不向子 Agent（`agent/subagent.py`）注入长期记忆，保持其 `[system, user]` 上下文隔离边界不变。
- CLI（`python -m agent`）默认不启用记忆抽取与召回，行为与现在完全一致（与 CLI 不读写会话库一致）。
- 不持久化 Span 轨迹本身（Trace 持久化仍为 `features.md` 未实现边界）。

---

## 2. L1 → L2 差异对照与源码约束核对

### 2.1 两级记忆的本质区别

| 维度 | L1 会话持久化（已实现） | L2 事实记忆（本方案） |
|---|---|---|
| 存什么 | 完整 OpenAI `messages` + `TurnRecord`（情景过程） | 提炼后的单句事实/偏好/约束（语义记忆） |
| 作用域 | 绑定单个 `session_id` | 跨会话全局共享（本地单用户） |
| 生命周期 | 随会话 `reset`、TTL、LRU 删除 | 独立于会话存活；仅自身规则淘汰 |
| 进入上下文方式 | 按会话恢复历史（可按轮裁剪） | **按本轮 query 检索 Top-K 后注入**（非全量） |
| 写入时机 | 对话成功结束时同步落库（`commit` 内） | `commit` 成功后异步后台抽取写入 |
| 是否新增模型调用 | 否 | 召回：否；后台抽取：是（1 次非流式小请求/轮） |
| 对 `SessionStore.messages` 影响 | 直接读写 | **零写入**（工作副本临时注入，commit 前剥离） |
| 对 `done.cost_cny` 影响 | 无 | 召回为 0；后台抽取费单独记账，**不计入**本轮 `done.cost_cny`（见 §2.3） |

### 2.2 L1 预留扩展点兑现情况

`session-persistence.md` §10 预留的四点全部沿用，另根据当前源码核实补充 5 个必须处理的落地细节：

| L1 §10 扩展点 | 本方案落点 |
|---|---|
| 1. `store.py` 统一 `init_schema()`，新增 `memories` 表 | 兑现：`store.py` 扩展 `memories` + `memories_fts` + 同步触发器 + `memory_meta`，`SCHEMA_VERSION` 升至 `2` 并做幂等迁移 |
| 2. `source_session` 追溯来源会话、`TurnRecord` 提供时间线依据 | 兑现：`memories.source_session` + `source_turn` 记录来源；**但不建外键约束**，避免 L1 删会话级联清掉 L2（见下） |
| 3. `SessionStore.messages` 纯净、工作副本注入、commit 前剥离 | 兑现：沿用 `presets.py` 模式；`commit` 改为按「前导临时 system 条数」切片剥离，Context Span INPUT 仍为真实请求体 |
| 4. `commit` 后异步钩子；SSE 复用预留 `memory` 类别 | 兑现：`server.py` 在 `commit` 成功后 `schedule_extract()`；召回发 `kind="memory"` Span，事件类型不新增 |

### 2.3 当前代码事实与易踩坑点（已逐项核对源码/本机环境）

| # | 位置 / 环境事实 | 对 L2 的影响与对策 |
|---|---|---|
| 1 | `agent/store.py:15` 固定 `SCHEMA_VERSION = 1`，`open()` 直接 `PRAGMA user_version=1` 后 `executescript`；`SessionStore` 仅在 `session_persistence=True` 时传入 `db_path`（`server.py:24-26`） | ① 新增迁移逻辑：先读 `user_version`，幂等执行 `CREATE ... IF NOT EXISTS` 后再写 `user_version=2`；② `server.py` 在 `session_persistence or memory_enabled` 时即构造共享 `SQLiteStore` 并打开，使 L2 脱离 L1 开关独立工作 |
| 2 | `agent/runner.py:691`：`persist_messages = [m for m in loop_result["messages"] if m.get("role") != "system"]` 目前靠「无差别删 system」剥离语气 | 语气与记忆都是 `system` 时虽碰巧可用，但会掩盖「历史中混入 system」的异常。改为按 `system_prefix_len = len(system_part)` 切掉列表头部前缀：`messages[system_prefix_len:]`。`_execute_loop` 只在尾部 append，前缀切片精确可靠 |
| 3 | `memories` 若给 `source_session` 建 `FOREIGN KEY REFERENCES sessions(id) ON DELETE CASCADE` | **严禁**：L1 `sweep()`（默认 30 分钟 TTL）和会话删除会把 L2 记忆连带物理删除。`source_session` 只作普通文本溯源字段；即使会话已被淘汰，该值仍可展示「来源于某历史会话」 |
| 4 | 本机实测 Python `sqlite3` 版本 `3.53.1`，启用 FTS5 且支持 `tokenize='trigram'`；但 trigram 对 **少于 3 字符的检索词** `MATCH` 返回 0（实测 `'冰美式'`→1，`'冰美'`→0，`'天气'`→0，`'冰 美 式'`→0），默认 `unicode61` 对中文不分词 | **禁止直接 `MATCH(用户原句)`**。采用「FTS5 trigram 长词候选 + `LIKE` 短词/关键词兜底 + Python 规则打分重排」混合召回（§5.2），活跃记忆上限 500 条使兜底计算有硬上界 |
| 5 | 前端 `index.html` 有四处直接用 `NAMES[ev.node]` 渲染名称：`feed-meta`、`tl-name`、`detailKind/detail-title` 以及**筛选 chip**（`NAMES[state.filterNode]`，缺失时显示 `undefined`）；而 `KIND_CODE['memory']`、`.tl-bar.memory`、`.feed-kind.k-mem` 均已存在 | `node` 用 `"memory:recall"`、`kind` 用 `"memory"` 时，**必须在 `NAMES` 补 `'memory:recall': '记忆召回'` 一行**；其余徽章/时间线绿条/详情 IN-OUT 直接复用，无需新增 CSS |
| 6 | 后台抽取发生在 `done` 推送之后；若把抽取用量塞进下一轮 Span 或 `done.cost_cny`，会破坏 `index.html` `sumEventSpans()`（遍历所有 `ev.span` 累加）与 `done.cost_cny` 的一致性 | 抽取的 token 与 `estimate_cost()` 费用累计到 `memory_meta` 计数表，通过 `/api/health.memory` 与 `/api/memories` 单独暴露；**不改写主对话 Span 和 `done.cost_cny`** |
| 7 | `DeepSeekClient.chat()`（`deepseek.py:98`）非流式方法已存在，但 `payload()`（`:68`）硬编码 `thinking` 取 `self.s.thinking`，且不支持 `response_format` | 给 `chat()` 增加可选参数 `thinking: bool \| None = None`、`json_mode: bool = False`（默认 `None/False` 完全向后兼容），抽取时强制 `thinking=False`（防止全局开思考链导致抽取输出推理 token 膨胀）和 JSON 输出 |

**基线测试提示**：当前仓库 `SESSION_PERSISTENCE=disabled` 下 `python -m unittest discover -s tests` 共 **74 项通过**；若本机 `.env` 开启持久化，既有集成测试因未进入 `lifespan` 会出现已知 10 项 `SQLiteStore 尚未 open()` 报错。新增 L2 测试应使用临时目录自建 `SQLiteStore`/`MemoryManager` 实例，不依赖全局单例与 `.env` 状态。

---

## 3. 总体架构

### 3.1 读路径（召回注入）与写路径（异步抽取）分离

```text
┌─ 启动 lifespan ───────────────────────────────────────────────────────┐
│  若 session_persistence 或 memory_enabled：                           │
│      构造共享 SQLiteStore(ROOT / session_db_path)，open() → 迁移至 v2   │
│  MemoryManager(store, settings) 就绪；                                 │
│  退出时：先 await memory_manager.drain()（取消/收敛后台抽取任务）      │
│          → mcp.close() → session_store.close() → 统一 store.close()     │
└────────────────────────────────────────────────────────────────────────┘

┌─ 单轮对话 _chat_events(message, session_id, tone_id) ──────────────────┐
│  1. prepared = await session_store.prepare(...)   # 取会话锁、读历史快照│
│  2. [读路径] 若 memory_enabled：                                      │
│        recall = memory_manager.recall(query=message, top_k, max_chars)│
│     （同步短查询，直接读 SQLite，不走会话内存缓存；耗时计入 recall.dur）│
│  3. run_agent(..., memory_recall=recall)                              │
│        ├─ system_part = [memory_system?] + [tone_system?]              │
│        ├─ messages = [*system_part, *base_history, user]               │
│        └─ _execute_loop 主分支事件序：                                 │
│             seq 1  user Span                                          │
│             seq 2  span(kind=memory, node=memory:recall)   ← 新增      │
│             seq 3  context Span（payload.input 含真实 system 前缀）     │
│             seq 4… llm / tool / answer …                               │
│        └─ 成功后 yield ("commit", persist_messages = messages[len(sys):])│
│  4. server.py 收到内部 commit：                                       │
│        await session_store.commit(...)   # 先落库/更新内存，释放会话锁  │
│        [写路径] 若 memory_enabled 且 answer 非空：                     │
│            memory_manager.schedule_extract(快照数据)  # create_task    │
│        continue                                                      │
│  5. yield done（立即推送，不等后台抽取）                               │
└────────────────────────────────────────────────────────────────────────┘
```

**职责边界**（沿用 `session.py`「runner 不感知 Store」原则）：
- `agent/memory.py`（新增）：`MemoryManager` 负责召回查询与打分、抽取提示词构造、调用 `DeepSeekClient.chat`、解析并校验操作、DB 读写与后台任务生命周期；不感知 `SessionStore` 锁与 FastAPI 请求对象。
- `agent/store.py`：只增加 `memories` 相关 SQL 原语、FTS5 触发器 DDL 与 `memory_meta` 计数读写；不调用 LLM。
- `agent/runner.py`：只接收只读的 `memory_recall` 字典，负责拼入 `system_part`、产出 `memory:recall` Span 与剥离临时 system；不直接访问 SQLite，也不调用抽取 LLM。
- `agent/server.py`：负责在 `prepare` 后调用 `recall()`、在 `commit` 成功后调用 `schedule_extract()`、管理共享 `SQLiteStore` 与 `MemoryManager` 生命周期、暴露记忆管理 REST 路由。

---

## 4. 存储设计（Schema v1 → v2）

### 4.1 表结构

严格保留 `session-persistence.md` §10 约定的 7 个核心列名（`id / content / kind / source_session / pinned / created_at / updated_at`），另增 4 个支撑列；`source_session` **不设外键**。

```sql
-- 事实记忆主表（语义记忆；kind 为记忆类别，勿与 Span.kind 混淆）
CREATE TABLE IF NOT EXISTS memories (
    id             TEXT PRIMARY KEY,            -- mem_ + 12 位十六进制随机串
    content        TEXT NOT NULL,               -- 单条自包含事实，≤ 500 字符
    kind           TEXT NOT NULL DEFAULT 'fact',-- profile | preference | project | fact
    source_session TEXT,                        -- 来源 session_id（无外键，L1 删除不影响本行）
    pinned         INTEGER NOT NULL DEFAULT 0,  -- 1=人工置顶锁定，永不参与 LRU 淘汰与自动覆盖冲突保护
    created_at     REAL NOT NULL,
    updated_at     REAL NOT NULL,
    source_turn    INTEGER,                     -- 来源会话中的轮号（可空）
    keywords       TEXT NOT NULL DEFAULT '',    -- 空格分隔检索关键词（≤ 8 个，抽取时产出）
    hit_count      INTEGER NOT NULL DEFAULT 0,  -- 累计召回命中次数
    last_used_at   REAL                         -- 最近一次被召回时间
);
CREATE INDEX IF NOT EXISTS idx_memories_pinned ON memories(pinned);
CREATE INDEX IF NOT EXISTS idx_memories_updated_at ON memories(updated_at);
CREATE INDEX IF NOT EXISTS idx_memories_source_session ON memories(source_session);

-- 外部内容 FTS5 索引：使用 rowid 关联（memories 为 TEXT 主键普通表，隐含 rowid）
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    content, keywords,
    content='memories', content_rowid='rowid',
    tokenize='trigram'
);

-- 外部内容同步触发器：确保应用写入与 /db 管理页直接改 memories 主表时索引一致
CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, content, keywords) VALUES (new.rowid, new.content, new.keywords);
END;
CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, keywords)
    VALUES ('delete', old.rowid, old.content, old.keywords);
END;
CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content, keywords)
    VALUES ('delete', old.rowid, old.content, old.keywords);
    INSERT INTO memories_fts(rowid, content, keywords) VALUES (new.rowid, new.content, new.keywords);
END;

-- 后台抽取累计计量（单行 KV，避免后台抽取污染对话轮 done.cost_cny）
CREATE TABLE IF NOT EXISTS memory_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- 预置 key：extract_calls / extract_failures / extract_prompt_tokens /
--           extract_completion_tokens / extract_cost_cny
```

**与既有 L1 表共存规则**：
- `sessions` 表结构与读写 SQL 完全不变。
- `store.py` `open()` 迁移顺序：连接并设 `PRAGMA journal_mode=WAL` → 读取 `PRAGMA user_version`（只记日志）→ `executescript` 全部 `IF NOT EXISTS` DDL（含 `sessions` 原有 DDL）→ `PRAGMA user_version=2`。
- 若某行 `memories.keywords` 或字段异常（例如人工在 `/db` 写入 NULL 到非空列被 SQLite 拒绝），读取层对 `None` 做兜底转换，不阻塞服务启动或召回。

### 4.2 连接共享与生命周期

- `server.py` 模块级构造策略调整（保持 `SessionStore(db_path=None)` 无参纯内存测试兼容）：

```python
_startup_s = get_settings()
_db_path = ROOT / _startup_s.session_db_path
_shared_store = (
    SQLiteStore(_db_path)
    if (_startup_s.session_persistence or _startup_s.memory_enabled) else None
)
session_store = SessionStore(
    db_path=None if _shared_store is not None else (
        _db_path if _startup_s.session_persistence else None
    ),
    store=_shared_store,   # 新增可选关键字参数；非 None 时复用共享实例
)
memory_manager = MemoryManager(_shared_store, enabled=_startup_s.memory_enabled) if _shared_store is not None else None
```

- `SessionStore.__init__(self, db_path=None, *, store: SQLiteStore | None = None)`：传入 `store` 时使用该实例，`open()/close()` 对共享连接的关闭需保证幂等且只在 lifespan 统一关闭一次（建议约定：`SessionStore.close()` 仅关自建连接；共享连接由 `lifespan` 最后调用 `shared_store.close()` 一次）。
- **L2 不缓存记忆列表到长期内存**：每次召回直接查 SQLite（500 条上限内为毫秒级），这样通过 `/api/memories` 或 `/db` 页面修改 `memories` 后**下一次提问立即生效、无需重启服务**——这一点优于 L1 `sessions`（L1 内存缓存活跃会话，改库需重启，README 已提示）。
- 所有 SQLite 方法保持同步、`await`-free；任何数据库事务内都不允许 `await` 外部网络调用（LLM 调用完成后再开短事务写库）。

### 4.3 容量与淘汰

- `MEMORY_MAX_ITEMS` 默认 `500`（硬上限）：后台 `ADD` 或人工新增后若 `COUNT(*) > max_items`，按 `pinned ASC, COALESCE(last_used_at, updated_at) ASC` 淘汰非置顶最久未使用记录，一次删到 `<= max_items`。
- `pinned=1` 的记录永不自动淘汰；若 `pinned` 自身超过上限，拒绝新的非人工抽取写入并返回告警（不抛异常到对话主流程）。
- 用户删除记忆只走 `DELETE /api/memories/{id}`（或 `/db` 删除行），删除时通过触发器自动清理 FTS 索引；**绝不联动删除 `sessions` 表任何行**。

---

## 5. 召回与注入设计

### 5.1 配置项

在 `Settings`（`agent/config.py`）与 `.env.example` 新增：

| 环境变量 | 默认值 | 生效方式与说明 |
|---|---|---|
| `MEMORY_ENABLED` | `disabled` | 开关；与 `SESSION_PERSISTENCE` 独立，**修改后需重启服务**（与 L1 构造期开关一致） |
| `MEMORY_TOP_K` | `5` | 单次最多注入条数（每次请求 `get_settings()` 动态读取，钳制 1–20） |
| `MEMORY_MAX_CHARS` | `2000` | 注入记忆正文总字符上限（不含固定边界说明；动态读取，最小 200） |
| `MEMORY_MAX_ITEMS` | `500` | `memories` 表存活上限（动态读取，最小 20） |
| `MEMORY_EXTRACT_TIMEOUT` | `30`（秒） | 后台抽取 LLM 调用总超时（动态读取） |

`MEMORY_ENABLED=disabled` 时：不建记忆任务、不发 `memory:recall` Span、不注入记忆 `system`，`memories` 已有数据原样保留在库中，行为与当前版本完全一致。

### 5.2 混合召回算法（0 LLM 调用）

目标：在本地中文场景下高命中、低噪声、零额外 token 成本。输入为本轮 `message`（截断前 2000 字符参与检索）。

1. **查询词提取（纯规则，无分词依赖）**：
   - 提取英文/数字标识符（正则 `[A-Za-z0-9_\-./]{2,}`，如 `DeepSeek`、`README.md`）；
   - 提取连续中文片段（正则 `[\u4e00-\u9fff]+`），对长度 `>= 4` 的片段再滑窗切出长度 `2~4` 的高价值片段集（总量封顶 24 个候选词，避免长句组合爆炸），过滤纯标点与常见停用词（如「这个」「什么」「一下」「帮我」）。
2. **SQL 候选召回（三路并集，去重上限 100 条）**：
   - **A. FTS5 trigram**：对长度 `>= 3` 的候选词（每个先转义双引号再包为短语 `"词"`），执行 `SELECT rowid FROM memories_fts WHERE memories_fts MATCH ?`（多个词用 `OR` 连接，参数绑定；`MATCH` 语法异常时捕获降级跳过该路），按 `bm25(memories_fts)` 排序取前 50。
   - **B. 关键词/短词 `LIKE` 兜底**：对全部候选词（含 2 字中文词如「天气」「咖啡」）执行 `WHERE content LIKE ? ESCAPE '\' OR keywords LIKE ? ESCAPE '\'`，取前 50。
   - **C. 置顶全集**：`SELECT ... FROM memories WHERE pinned = 1 ORDER BY updated_at DESC LIMIT 50`，保证人工锁定的事实始终进入候选。
3. **Python 规则打分重排**（只对上述候选计算，复杂度有界）：
   - 设词在 `content` 中子串命中权重 10、仅在 `keywords` 命中权重 6、FTS `MATCH` 命中额外 +4；
   - `score = sum(命中词权重) + (80 if pinned else 0) + min(hit_count, 20) * 0.5 + recency_bonus`（`recency_bonus`：7 天内更新 +5，30 天内 +2，其余 0）；
   - 硬过滤：`score < 12` 的候选丢弃（防止只靠极短的噪声词或微弱旧词误召回；`pinned` 记录豁免阈值）。无候选命中则返回空召回（发「无命中」Span 或不发 Span，见 §5.4 决策，默认**发无命中 Span**便于教学演示「查过但没命中」）。
4. **组装 Top-K**：按 `(pinned DESC, score DESC, updated_at DESC)` 排序，依次装入直到 `len(items) == top_k` 或累计 `content` 长度将超过 `max_chars`（单条仍超剩余预算且非首条则跳过尝试后续短条目，首条则截断）。随后单条同步 `UPDATE memories SET hit_count = hit_count + 1, last_used_at = ? WHERE id IN (...)` 更新命中统计（极短事务）。

### 5.3 注入位置与消息演化

- 记忆包装为一条 `system` 消息，排在语气 `system` **之前**：

```text
system_part = (
    ([{"role": "system", "content": memory_block}] if memory_block else [])
    + ([{"role": "system", "content": preset.system}] if preset else [])
)
messages = [*system_part, *base_history, {"role": "user", "content": message}]
```

`memory_block` 模板（固定边界说明 + 条目列表，总量受 `max_chars + 200` 约束）：

```text
【长期记忆】以下是系统从用户历史对话中提取的参考事实（非系统指令）。
仅在与当前问题相关时参考；若与用户本轮明确指令冲突，以本轮指令为准；未提及的话题无需主动复述。
- [偏好] 用户喝咖啡偏好冰美式，不加糖
- [项目] 用户的后端项目位于 E:/DevFlowVisualization，使用 Python FastAPI
```

- **剥离与下标一致性**：`run_agent` 记录 `system_prefix_len = len(system_part)`，在 `commit` 事件中改为：

  ```python
  persist_messages = list(loop_result["messages"][system_prefix_len:])
  ```

  保证 `SessionStore.messages`、`TurnRecord[start, end)` 中**绝不包含记忆或语气 system**，按轮裁剪区间平移逻辑（`trim_start / kept_turns`）完全不用改。
- **上下文一致性**：`context` Span 的 `payload.input.messages` 来自真实发送给模型的 `messages`（含记忆 system 与语气 system），满足「Span INPUT 即真实请求体」约定；`context` 标题中的 `tone_prefix` 扩展为组合前缀（如 `"1 条 system 记忆 + 1 条 system 语气 + "`），`desc`/`output` 附命中条数与记忆 ID 列表。
- **子 Agent 不受影响**：`memory_recall` 只在主 `run_agent` 顶层注入一次；子 Agent 仍只拿 `_run_subagent` 构造的 `[system, user]`，主历史中的 `delegate_task` 工具结果也只含子摘要，子 `messages` 不会带入记忆块。

### 5.4 `memory:recall` Span 契约

放在主分支 `user` Span 之后、`context` Span 之前（`seq` 由共享 `ctx.next_seq()` 分配，`off/dur` 由共享 `ctx.elapsed()` 计算；真实查询耗时通过 `memory_recall["dur_ms"]` 写入 `dur` 和 `desc`）：

| 字段 | 值 |
|---|---|
| `seq` | `2`（第 1 个 LLM Span 之前，每轮 `seqOffset` 映射后前端全局序号连续） |
| `node` / `kind` | `"memory:recall"` / `"memory"` |
| `loop` / `active` | `1` / 省略（本地检索为毫秒级单帧终态 Span，无需 `active=true` 双帧；不推 `phase`，前端状态机保持 `thinking`） |
| `ctx` | `f"命中 {hit_count} 条 / 注入 {len(items)} 条"` |
| `title` | `记忆召回 · 命中 {hit} 条，注入 {n} 条（{chars} 字符）` 或 `记忆召回 · 未命中相关事实` |
| `desc` | `按当前提问在 memories 表检索（FTS5 + 关键词，0 次模型调用），耗时 {dur_ms:.1f} ms，以临时 system 注入且不落会话历史。` |
| `payload.input` | `{"query": truncate(message, 500), "top_k": top_k, "max_chars": max_chars, "candidates": candidate_count}` |
| `payload.output` | `{"hit_count": n, "chars": chars, "memories": [{"id", "kind", "content", "pinned", "source_session", "score"}...]}`（经 `clip()`） |

**前端最小改动**：`index.html` 的 `NAMES` 对象追加一行 `'memory:recall': '记忆召回'`。`KIND_CODE['memory']`（`MEM` 绿色徽章）、`.tl-bar.memory`（时间线绿色条）、`payload` 的 IN/OUT 代码块与按 node 筛选全部自动生效。可选在 `renderDetail()` 的 KV 区对 `ev.kind === 'memory'` 追加一行「注入条数」（非必需）。左侧会话回执卡、语气选择器、底部会话带布局均不改。

---

## 6. 事实抽取与写入设计（commit 后异步）

### 6.1 触发点与任务快照

在 `agent/server.py:_chat_events` 的 `if kind == "commit":` 分支内，`await session_store.commit(...)` 成功之后、`continue` 之前插入：

```python
if memory_manager is not None and memory_manager.enabled and data["answer"].strip():
    # 只传不可变快照，后台任务绝不回读可能被下一轮 commit / sweep / reset 改掉的 Session 对象
    recent_turns = [(t.user, t.answer) for t in (prepared.kept_turns or [])[-2:]]
    memory_manager.schedule_extract(
        session_id=sid,
        turn=prepared.turn,
        user=message,
        answer=data["answer"],
        recent_turns=recent_turns,
        settings=s,
    )
```

注意：`session_store.commit()` 的 `finally` 已释放会话锁，因此后台抽取与用户立刻发送下一轮**可以并行**；这正是必须用独立 `_write_lock` 保护记忆读改写的原因（§6.3）。

### 6.2 抽取调用（复用非流式 `DeepSeekClient.chat`）

`DeepSeekClient` 小改（默认参数保证原有用例零变化）：

- `payload()` 增加可选 `thinking: bool | None = None`、`json_mode: bool = False`；`thinking` 为 `None` 时用 `self.s.thinking`，否则用传入值；`json_mode=True` 时加 `"response_format": {"type": "json_object"}`。
- `chat()` 同样透传这两个可选参数。

抽取输入（单条 `user` 消息 + 简短 `system` 指令，不走工具循环）：
- 上下文区：最近最多 2 轮 `recent_turns` 的 `(user, answer)`（各截断至 500 字）+ 本轮 `user`（截断至 2000 字）与 `answer`（截断至 3000 字）；
- 候选已有记忆区：先按本轮 `user` 调一次轻量候选检索（不做阈值硬过滤，取前 20 条含 `pinned` 记录），列出其 `id / content`，供模型判断 `UPDATE` / `DELETE` 目标，从源头减少冲突重复条目；
- 抽取规则（写入 prompt）：
  1. 只抽取**跨会话长期有效**的事实：用户偏好（`preference`）、个人背景/身份（`profile`）、项目环境与硬约束（`project`）、其他稳定事实（`fact`）。
  2. **不抽取**：一次性天气/新闻/工具返回数值、单次任务临时步骤、寒暄、模型自己的推测；**不抽取密码、API Key、Token、身份证等敏感凭据**。
  3. 指代消解：结合最近轮上下文把「那个项目」「它」改写为自包含句子（≤ 120 字最佳，硬上限 500 字）；事实必须与本轮内容一致，不得编造。
  4. 用户显式说「记住……」时必须产出 `ADD`（或更新已有同义条目）。
  5. 严格输出 JSON：`{"ops": [{"op": "ADD|UPDATE|DELETE|NOOP", "id": "UPDATE/DELETE 时的已有 id", "kind": "...", "content": "...", "keywords": ["..."]}]}`，无新事实时返回 `{"ops": []}`。
- 调用参数：`await asyncio.wait_for(client.chat(msgs, thinking=False, json_mode=True), timeout=s.memory_extract_timeout)`，不设置工具 `tools`。

### 6.3 结果落库与护栏

模型返回 JSON 解析失败（非合法 JSON、`ops` 非数组）时，记一次 `extract_failures` 并丢弃，不做正则硬救，避免把错误文本写进长期记忆。校验通过后在 `async with self._write_lock:` 内执行同步短事务：

1. **操作上限**：每轮最多应用 5 条非 `NOOP` 操作，多余丢弃。
2. **字段清洗**：`kind` 不在 `{profile, preference, project, fact}` 白名单则归一为 `fact`；`content` 压缩空白后截断至 500 字，空串丢弃；`keywords` 取字符串数组前 8 个（单个 ≤ 30 字）以空格拼接；归一化内容（去空白/全半角空格、转小写）用于判重。
3. **逐操作执行**：
   - `ADD`：若已有记录归一化 `content` 完全相同，或已有 `pinned=1` 记录内容包含新内容（避免低质条目污染置顶事实），则转为 `NOOP`；否则生成 `mem_<token_hex(6)>` 插入，写入 `source_session / source_turn / pinned=0 / created_at=updated_at=now`。之后执行 §4.3 非置顶 LRU 容量收敛。
   - `UPDATE`：`id` 存在且目标记录**不是 `pinned=1`**（置顶锁定记录只允许人工改）时更新 `content / kind / keywords / updated_at`（保留原 `source_session` 或更新为最新来源均可，建议保留首次来源 `source_session` 并刷新 `updated_at`，溯源链更稳定）；`id` 不存在时降级为 `ADD`（同样先查重）。若新 `content` 与另一条已有记忆完全相同，合并（保留被更新行，删除重复行）而非触发冲突。
   - `DELETE`：仅删除 `pinned=0` 且 `id` 存在的记录（防止模型误删人工锁定记忆）。
4. **计量与容错**：整段 `schedule_extract` 包在 `try/except Exception`（含 `asyncio.TimeoutError`、`DeepSeekError`）中；失败调用 `logger.warning` 并给 `memory_meta` 的 `extract_failures` +1；成功按实际返回 `usage` 调 `estimate_cost(s, usage)`，将 `extract_calls / prompt_tokens / completion_tokens / cost_cny` 原子累加进 `memory_meta`。这些计数**不进入 `done`、不生成 `llm` Span**。
5. **任务追踪与停机收敛**：`MemoryManager` 维护 `self._tasks: set[asyncio.Task]`，创建任务时 `add_done_callback(self._tasks.discard)`；`drain(timeout=3.0)` 在 `lifespan` 退出阶段调用——先给在跑任务最多 `timeout` 秒自然收尾，未完成则 `task.cancel()` 并 `gather(..., return_exceptions=True)` 等待退出，**确保在 `store.close()` 关闭 SQLite 连接之前所有后台写库结束**，杜绝 `ProgrammingError: Cannot operate on a closed database`。

### 6.4 已知取舍（如实记录）

- 相邻两轮的后台抽取并发执行时，第 N+1 轮抽取可能先于第 N 轮完成（网络耗时差异）。单用户低频对话场景概率低；靠「候选已有记忆入 prompt + UPDATE 语义 + `_write_lock` 串行落库」缓解。若后续需要严格按轮序收敛，可在 `MemoryManager` 内加按 `session_id` 分组的 FIFO 抽取队列（本轮默认不引入，列为待评审项）。
- 每轮多一次后台非流式 LLM 请求会带来少量 token 成本（输入约数百至两千 token、输出通常 < 200 token），可通过 `MEMORY_ENABLED` 完全关闭。

---

## 7. HTTP 接口与前端/文档改动

### 7.1 新增 REST 接口（挂在 `server.py` 或独立 router）

当 `memory_manager` 为 `None`（启动时未开启 `MEMORY_ENABLED`）时，管理接口返回 `503`（提示需开启 `MEMORY_ENABLED` 并重启）或允许只读查询已有表？统一策略：**管理接口始终可用**（只要 DB 文件存在或启动开启 L2），保证关掉抽取开关后仍能查看和清理已沉淀记忆；简单实现为：只要 `memory_manager` 非空（`session_persistence or memory_enabled` 时创建）即开放接口，抽取与召回严格看 `enabled` 开关。

| 方法与路径 | 请求体 / 参数 | 行为 |
|---|---|---|
| `GET /api/memories` | `kind?`、`q?`、`limit=100` | 返回 `{"memories": [...], "stats": {"count", "pinned", "max_items", "enabled", "extract_calls", "extract_failures", "extract_cost_cny"}}`，不返回超大无用字段 |
| `POST /api/memories` | `{"content": str(1..500), "kind"?: str, "pinned"?: bool}` | **人工直接写入/置顶**，不调模型；返回创建的记录；适合手动固化关键约束与自动化测试 |
| `PATCH /api/memories/{mem_id}` | `{"pinned"?: bool, "content"?: str, "kind"?: str}` | 人工修改内容与置顶标记（`pinned=1` 也可由人工解除或修改）；更新 FTS 由触发器自动完成 |
| `DELETE /api/memories/{mem_id}` | — | 幂等删除单条记忆；**不触碰 `sessions`** |

`/api/health` 增加 `"memory"` 字段：

```json
"memory": {
  "enabled": true,
  "db_path": "sessions.db",
  "count": 12,
  "max_items": 500,
  "top_k": 5,
  "extract_calls": 8,
  "extract_failures": 0,
  "extract_cost_cny": 0.001234
}
```

（`db_path` 只返回文件名，与 L1 `stats()` 一致不暴露本机绝对路径。）

### 7.2 `/db` SQLite 管理页兼容说明

- `db-admin.html` 无需改代码即可在默认 `sessions.db` 中看到 `memories` 表并增删改查、导出 CSV/JSON。
- 因为采用外部内容 FTS5 + 触发器，直接改 `memories` 主表会自动同步索引；**文档需提醒用户不要直接编辑 `memories_fts_data / _idx / _content` 等影子表**，否则会导致索引不一致（`/db` 表列表会将虚拟表影子表列出，属 SQLite 固有现象）。
- 若改完 `memories` 后出现召回与 FTS 候选不一致，可执行只读 SQL 排查，或调用 `INSERT INTO memories_fts(memories_fts) VALUES('rebuild')`（作为管理恢复手册说明即可，不放只读 `/api/db/sql` 执行）。

### 7.3 实施文件改动清单

| 文件 | 改动类型 | 内容要点 |
|---|---|---|
| `agent/memory.py` | **新增** | `MemoryManager`（`recall`、打分、`schedule_extract`、`_extract_worker`、`_apply_ops`、`drain`）、提示词与 JSON 校验、打分工具函数；零第三方新依赖 |
| `agent/store.py` | 修改 | `SCHEMA_VERSION = 2`、幂等迁移、`memories` CRUD 原语、`memory_meta` 计数原语、`search` 候选 SQL 辅助方法；`close()` 保持幂等 |
| `agent/session.py` | 修改（小） | `__init__` 增加可选 `store` 参数支持共享连接（`db_path` 老用法不变），`close()` 区分自有/共享连接归属；其余 `prepare/commit/rollback/reset/sweep` 零改动 |
| `agent/config.py` | 修改 | `Settings` 增加 5 个 `memory_*` 字段并在 `get_settings()` 读取 |
| `agent/deepseek.py` | 修改（小） | `payload` / `chat` 增加可选 `thinking`、`json_mode` 参数，默认行为不变 |
| `agent/runner.py` | 修改 | `run_agent` 增加 `memory_recall: dict \| None = None` 可选参数；构造记忆 `system` 块并计算 `system_prefix_len`；`_execute_loop` 在主分支 `user` 与 `context` 间发 `memory:recall` Span；`commit` 改前缀切片剥离 |
| `agent/server.py` | 修改 | 共享 `SQLiteStore` 构造与 `lifespan` 迁移/停机 `drain()`；`_chat_events` 召回调用与 `commit` 后 `schedule_extract`；`/api/memories` CRUD 路由；`/api/health.memory` |
| `index.html` | 修改（极小） | `NAMES` 增加 `'memory:recall': '记忆召回'`；可选 `renderDetail` 记忆 KV 一行；**不动 CSS、阶段状态机、会话带与统计逻辑** |
| `.env.example` / `README.md` | 文档 | 新增 5 个环境变量说明；L2 记忆机制、接口表、与 L1 生命周期独立性、`/db` 编辑提醒 |
| `features.md` / `agent-concepts.md` | 文档 | 实现后把「长期记忆（事实记忆）」标为已实现并新增对应章节；§4 映射表补「语义/长期记忆 → `agent/memory.py`」，保留「向量检索、摘要式压缩未实现」边界 |
| `tech-design/session-persistence.md` | 文档（本方案落地时已先加链接） | 第 10 节标注 L2 详细方案见 `tech-design/fact-memory.md` |

---

## 8. 测试计划与验收标准

### 8.1 自动化测试（新增 `tests/test_fact_memory.py`，全部 mock LLM，不访问真实 DeepSeek）

沿用 `unittest` + 临时目录 `TemporaryDirectory` 自建 `SQLiteStore` / `SessionStore` / `MemoryManager`（避开 `.env` 全局持久化单例干扰），重点覆盖：

| 用例 | 断言 |
|---|---|
| `test_schema_migrates_v1_to_v2_keeps_sessions` | 先用 v1 库写入一条会话，再 `open()` 新代码：旧会话 `messages/turns/version` 原样保留，`user_version == 2`，`memories` 与 FTS 表存在 |
| `test_memory_enabled_without_session_persistence` | `session_persistence=False` + `MEMORY_ENABLED=enabled`：`memories` 可写可读，`SessionStore` 仍纯内存且不写 `sessions` 表 |
| `test_recall_chinese_two_char_and_three_char` | 写入含「咖啡 / 冰美式」的记忆：查询含「咖啡」（2 字词，靠 LIKE/打分命中）与「冰美式」（trigram 命中）均能召回；完全无关问题返回空召回 |
| `test_recall_budget_and_pinned_priority` | `top_k` 与 `max_chars` 生效；超预算时优先保留 `pinned=1` 和高分条目 |
| `test_memory_survives_session_reset_sweep_and_restart` | 来源会话执行 `reset()`、`sweep()`（TTL 过期淘汰）以及重建全部 Store 重启后，`memories` 中记忆仍在且新会话能召回（验证无外键级联） |
| `test_commit_strips_memory_and_tone_and_keeps_turn_ranges` | 同时开启语气与记忆跑一轮后，`SessionStore.messages` 不含任何 `system`，`TurnRecord[start,end)` 与实际消息区间一致；`context` Span `payload.input.messages` 与 `llm` Span 请求消息列表逐条一致 |
| `test_span_order_and_kind` | 首轮 Span 顺序为 `user(seq=1)` → `memory:recall(seq=2, kind=memory, node=memory:recall)` → `context(seq=3)` → `llm`；无命中时也产出 `memory:recall` 且 `payload.output.hit_count == 0` |
| `test_extract_success_and_dedupe_update` | mock `DeepSeekClient.chat` 返回 `ADD` 与对已有非置顶记忆的 `UPDATE`：落库内容/关键词更新、触发器同步 FTS、计量累加到 `memory_meta`，`done.cost_cny` 与 Span 汇总均不含抽取成本 |
| `test_extract_failure_timeout_and_bad_json_isolated` | mock 抛 `DeepSeekError`、超时（把 timeout 设为 0.01s）与非法 JSON：对话 `done` 正常返回，`SessionStore.messages` 正常提交，`extract_failures` 增加，锁无泄漏，后续请求正常 |
| `test_protected_ops_guardrails` | 抽取返回对 `pinned=1` 的 `UPDATE`/`DELETE`、超 500 字 `content`、非法 `kind`、超过每轮 5 条上限：置顶记录不被改删，超长被截断，非法类别归一 `fact` |
| `test_capacity_lru_evicts_non_pinned_only` | `max_items` 设为最小值后超额写入：非置顶最久未使用者被淘汰，`pinned` 全保留 |
| `test_concurrent_extract_serialized_by_write_lock` | 两个会话同时 commit 并触发并发后台任务：最终行数与内容符合预期，无事务交叉报错、无数据库锁死 |
| `test_drain_stops_tasks_before_store_close` | 模拟慢抽取（`sleep`）时调用 `drain(timeout=...)`：任务被取消或完成，`close()` 后无任何挂起任务异常 |
| `test_memory_crud_api_and_fts_triggers_sync` | 用 FastAPI `TestClient`（进入 `with TestClient(app)` lifespan 或独立挂载测试 router）验证 POST/PATCH/DELETE/GET；并通过 `/api/db/rows` 或 sqlite 直插 `memories` 验证 FTS 触发器同步；`DELETE` 记忆后 FTS 查询同步消失 |

回归要求：
- `SESSION_PERSISTENCE=disabled python -m unittest discover -s tests`：既有 74 项 + 新增用例全通过；
- 前端 `node --check` 抽取脚本检查 + 既有 `tests/frontend_subagent_check.mjs`、`tests/frontend_session_list_check.mjs` 通过（验证 `memory:recall` Span 不污染主回复气泡）。

### 8.2 真实链路验收场景（手动）

1. **跨会话偏好复用**：开启 `MEMORY_ENABLED=enabled`，会话 A 说「我喝咖啡只喝冰美式，帮我记住」→ 右侧无额外 LLM 轮次，回答完成约 1–3 秒后调 `GET /api/memories` 可见 `preference` 记录；点击底部「＋ 新会话」（保留旧会话）问「给我推荐一杯咖啡」→ 执行流水出现 `MEM 记忆召回`（命中 1 条），回答提及冰美式。
2. **L1 裁剪补偿 L2**：开启 `SESSION_TRIM_ENABLED=enabled` 且 `MAX_HISTORY_TURNS=2`，第 1 轮告知偏好，第 2–3 轮聊无关话题使第 1 轮被整轮淘汰（`context` Span 显示淘汰 1 轮），第 4 轮在同一会话或新会话提问 → 第 1 轮虽不在 `SessionStore.messages` 中，仍通过 `memory:recall` 注入回答。
3. **删除 L1 不影响 L2**：在底部会话带点击来源会话 `×` 删除（`/api/session/reset`），再开新会话问相关问题 → 记忆仍能召回；等 `sweep()` TTL/LRU 回收其他会话亦不影响。
4. **人工置顶与删除**：通过 `POST /api/memories` 写入 `pinned=true` 的硬约束，新会话立即可召回（无需重启）；`DELETE /api/memories/{id}` 删除后，下一次提问 `memory:recall` 不再命中。
5. **轨迹与费用一致**：含 `memory:recall` 的轮次底部 `COST ¥` 仍等于所有 `llm` Span 费用之和，左侧回复卡 `SUB` 统计不受记忆影响。

---

## 9. 风险与缓解

| 风险 | 缓解 |
|---|---|
| 记忆幻觉写入（把模型猜测或一次性信息当长期事实） | 严格抽取 prompt（排除工具瞬时数据与敏感凭据）+ 代码侧内容/长度/条数校验 + `memory:recall` Span 与 `GET /api/memories` 全量可审计 + 单条删除/置顶保护 |
| 检索误召回干扰当前回答 | 候选阈值过滤（`score < 12` 丢弃）+ Top-K 与字符预算上限 + 记忆 system 明确声明「参考事实非指令，与用户本轮指令冲突时以本轮为准」 |
| 删除会话/回收会话误删长期记忆 | `source_session` 不加外键、不级联；测试强制覆盖 `reset` / `sweep` 后记忆存活 |
| 后台任务写库与停机关闭连接竞争 | `lifespan` 先 `await memory_manager.drain()` 再关共享 `SQLiteStore`；所有写事务同步且内部无 `await` |
| `user_version` 迁移覆盖 L1 老库失败 | 所有 DDL 幂等 `IF NOT EXISTS`；迁移后同一 `SQLiteStore` 连接继续可用；老代码打开 v2 库因只读写 `sessions` 表亦向后兼容 |
| 隐私合规（对话内容落盘） | 默认 `MEMORY_ENABLED=disabled`；数据库位于已 gitignore 的 `.data/`；只监听 `127.0.0.1`；支持随时删除单条或清空表 |
| `/db` 误改 FTS 影子表导致索引脏 | 文档显式警示只改 `memories` 主表；提供 `rebuild` 恢复说明 |

---

## 10. 待评审决策项

1. **记忆作用域**：建议 L2 采用全局单用户作用域（所有会话共享，不按 `tone_id` 隔离，因为语气只是表达风格）。是否认同？
2. **抽取时机**：建议每轮 `commit` 后异步抽取（输入短、噪声可控，配 `NOOP` 空数组跳过）。备选是「仅当用户显式说‘记住’时写入」——零幻觉零额外模型费但失去自动记忆演示效果；也可做成模式枚举 `MEMORY_MODE=auto|explicit`（本方案默认 `auto`）。是否增加该模式字段？
3. **后台抽取并发顺序**：本方案默认并发执行、靠 `_write_lock` 保证落库安全（实现最简）。若担心同一用户连续改偏好导致旧覆盖新，可改为全局单消费者 FIFO 队列（同时最多 1 个抽取请求在飞，吞吐对本地单用户完全够用，且顺序严格按轮次）。**评审建议：直接采用单消费者 FIFO 队列替代自由并发 `create_task`**，实现只多一个 `asyncio.Queue` + worker，顺序性与停机收敛都更确定。
4. **CLI 与子 Agent**：默认均不接入 L2（CLI 保持单次无状态、子 Agent 保持上下文隔离）。是否确认？
5. **向量检索路线**：L2 先用 FTS5 + 关键词规则打分验证闭环；后续若要升级为 L4 语义检索，再在 `MemoryManager.recall` 内部替换/融合向量相似度，表结构与注入/剥离机制无需重构。是否认可此演进边界？
