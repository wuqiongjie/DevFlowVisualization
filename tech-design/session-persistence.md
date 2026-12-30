# L1 会话持久化技术方案（SQLite 落盘）

> 状态：**已实现**（`agent/store.py`、`agent/session.py`、`agent/server.py`、`agent/config.py`、`index.html` 与 `tests/test_session_persistence.py`；全量 60 项测试通过）。本方案在 `tech-design/multi-turn-chat.md`（方案 A：服务端内存会话）之上叠加跨进程重启的持久化能力，不覆盖原方案；已实现能力以 `features.md` 为准，概念映射见 `agent-concepts.md`。后续 L2 事实记忆的扩展点见第 10 节。

## 1. 目标与范围

### 1.1 目标

1. 服务进程重启后，前端携带原有 `session_id` 发起请求时，能够续接此前已提交的全部轮次（含 `assistant.tool_calls` 与 `role=tool` 完整闭环），实现「重启不丢会话」。
2. 保留 `SessionStore` 现有的 `prepare / commit / rollback / reset / sweep` 事务语义、按轮裁剪、并发锁与 TTL/LRU 回收，运行时行为与内存版保持一致。
3. 前端仅增加 `session_id` 的本地持久化，SSE 事件类型、`ChatRequest` 结构与执行流水可视化逻辑均不变更。
4. 为 L2 事实记忆预留统一数据库访问层、来源会话追溯链与 `commit` 后异步扩展点。

### 1.2 非目标

- 不做 L2 跨会话事实记忆、自动事实抽取与记忆管理接口（见第 10 节扩展点）。
- 不做 L3 摘要式压缩与工具结果卸载（仍沿用整轮淘汰 + 字段级截断）。
- 不做多用户鉴权与租户隔离（项目定位为本地单用户开发工具，默认监听 `127.0.0.1`）。
- 不做多进程 / 多 worker 共享同一数据库文件的并发写入（仅支持单进程服务）。
- 不改变 CLI 单次调用行为（`python -m agent "..."` 不读写会话库）。

## 2. 现状定位与约束

| 位置 | 现状 | 持久化改造影响 |
|---|---|---|
| `agent/session.py:234-239` | `SessionStore.__init__` 持有 `dict[str, Session]` 与 `dict[str, asyncio.Lock]` | 增加可选持久化后端；无参构造仍为纯内存，保证现有测试零改动 |
| `agent/session.py:305-346` | `prepare()` 惰性 `sweep`，按 `session_id` 命中内存或新建，取锁后计算裁剪预览 | 启动时从库加载活跃会话；未知 `session_id` 仍按新会话处理。实现时在**取锁之后**才读取 `Session` 对象，兼容 `commit` 替换新实例后的并发等待者 |
| `agent/session.py:348-398` | `commit()` 覆盖 `messages`、平移 `TurnRecord[start, end)`、`version += 1`，`finally` 释放锁 | 持久化写入与内存状态在同一把锁内完成，先落库成功后替换内存 |
| `agent/session.py:400-402` | `rollback()` 仅释放锁 | 不变；不写库，保证失败不污染历史 |
| `agent/session.py:404-410` | `reset()` 持锁删除内存会话 | 同步删除库中对应行 |
| `agent/session.py:274-303` | `sweep()` 按 TTL 与 LRU 淘汰并清理孤儿锁；`clear()` 清空内存 | `sweep()` 同步删除库中淘汰行；`clear()` 语义调整见下 |
| `agent/server.py:25-34` | `lifespan` 退出时调用 `session_store.clear()` | **必须调整**：关闭 DB 连接并释放内存缓存，不得删除持久化数据 |
| `agent/server.py:65-121` | `_chat_events()` 编排 `prepare → run_agent → commit → finally rollback` | 不变；`commit` 内部事件继续由 `SessionStore` 处理 |
| `agent/config.py:42-104` | `Settings` 无数据库相关配置 | 新增持久化开关与数据库路径两项配置 |
| `index.html` | `LIVE_SESSION.sessionId` 仅存 JS 内存，刷新即丢失 | 增加 `localStorage` 读写与「新会话」时清除 |

**协议与一致性硬约束**：

1. OpenAI / DeepSeek Chat Completions 要求 `role=tool` 消息与前置 `assistant.tool_calls[].id` 一一对应且顺序不变；`messages` 与 `TurnRecord` 的 `[start, end)` 区间必须**同事务写入**，否则重载后按轮裁剪会切在工具闭环中间导致 400。
2. `SessionStore.messages` 仍是唯一的运行时真源，数据库是它的**持久化镜像**；采用「启动时全量加载 + 变更时同步镜像」策略，避免引入双真源与复杂的一致性协议。
3. SQLite 写入发生在会话 `asyncio.Lock` 内，使用标准库 `sqlite3` 同步短事务即可（本地单文件、单会话每次写几 KB、无跨进程竞争），无需引入 `aiosqlite` 等新依赖。

## 3. 总体架构

```text
启动：lifespan → SessionStore.open(db_path)
                  ├─ init_schema()（建表 + PRAGMA）
                  └─ load_all()（加载未过期会话到 _sessions，重建 _locks）

请求：POST /api/chat[/stream]
  前端 localStorage(session_id) ──► server.py ──► prepare(sid, msg, settings)
                                                    ├─ sweep(settings) → 同步删库淘汰行
                                                    ├─ 命中 _sessions → 返回只读快照
                                                    └─ acquire(sid lock)
                                                  run_agent(history, ...)
                                                    └─ ("commit", {...}) ──► commit()
                                                          ├─ 计算新 Session 与 TurnRecord
                                                          ├─ db.upsert(session)（事务成功）
                                                          └─ 替换 _sessions[sid] → release lock
                                                  done(session_id, turn) ──► 前端写回 localStorage

关闭：lifespan 退出 → SessionStore.close()（释放内存与锁，关闭连接，保留库文件）
```

职责边界：

- **新增 `agent/store.py`**：统一 SQLite 连接管理、建表与序列化/反序列化；只暴露 `open / close / load_all / upsert / delete / delete_many / count` 等存储原语，不感知 `asyncio.Lock`、裁剪算法或 HTTP。L2 在同一 `init_schema()` 中增加 `memories` 表即可。
- **`agent/session.py`**：仍是会话状态所有者；持锁决定何时读、写、淘汰，DB 只作为持久化后端被调用。
- **`agent/server.py`**：仅调整 `lifespan` 的连接生命周期与 `session_store` 构造方式；`_chat_events` 与全部路由契约不变。
- **`index.html`**：仅管理 `session_id` 的本地持久化。

## 4. 存储设计

### 4.1 数据库位置与连接

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `SESSION_PERSISTENCE` | `disabled` | `enabled` 时启用 SQLite 落盘；默认关闭以保持现有行为与测试基线 |
| `SESSION_DB_PATH` | `<ROOT>/.data/sessions.db` | 相对路径按项目根目录解析；父目录不存在时自动创建 |

`.data/` 与 `*.db` 加入 `.gitignore`，避免对话内容进入版本库。

连接参数：`sqlite3.connect(path)`，启用 `PRAGMA journal_mode=WAL`、`PRAGMA synchronous=NORMAL`、`PRAGMA busy_timeout=1000`；通过 `PRAGMA user_version` 记录 schema 版本。单连接由 `SessionStore` 持有复用，所有调用点均处于对应会话锁或启动/关闭阶段。

### 4.2 表结构

```sql
CREATE TABLE IF NOT EXISTS sessions (
    id          TEXT PRIMARY KEY,
    messages    TEXT NOT NULL,   -- json.dumps(Session.messages, ensure_ascii=False)
    turns       TEXT NOT NULL,   -- json.dumps([asdict(t) for t in Session.turns], ensure_ascii=False)
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    version     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sessions_updated_at ON sessions(updated_at);
```

- `TurnRecord` 以 `asdict()` 序列化，加载时按字段重建，保留 `turn / user / answer / usage / cost_cny / loops / tools / created_at / start / end`。
- `messages` 为 OpenAI `messages` 数组原文，禁止在序列化层做截断或改写；裁剪仍由 `session.py` 的 `_trim_history()` 在提交前完成。
- 载入时若某行 JSON 损坏或字段缺失，跳过该行并记录告警，不阻塞服务启动；该 `session_id` 后续请求按新会话处理。

### 4.3 事务与一致性

`commit()` 顺序调整（仍在同一把会话锁内）：

1. 在现有逻辑基础上计算新的 `messages`、`turns`、平移后的 `[start, end)`、`updated_at` 与 `version`，构造临时 `Session` 对象，**不先修改 `self._sessions`**。
2. 调用 `store.upsert(new_session)`，以单条 `INSERT OR REPLACE` 事务写入 `messages / turns / created_at / updated_at / version`。
3. 写库成功后替换 `self._sessions[sid] = new_session`；写库失败则抛出异常，由 `server.py` 的 `finally` 执行 `rollback()` 释放锁，内存保持上一轮状态。

由此保证「磁盘成功而内存失败」或「内存成功而磁盘失败」都不会发生；`commit` 在 `server.py` 中位于 `done` 之前 yield，落库异常会直接中断本轮 SSE 并转为错误，不会向前端回报已完成。

`reset()` 在锁内先 `store.delete(sid)` 再 `self._sessions.pop(sid, None)`；`sweep()` 淘汰会话时同步调用 `store.delete_many(removed_ids)`，孤儿锁清理逻辑不变。

### 4.4 生命周期与启动加载

- `SessionStore.open(db_path)`：建表 → 读取全部行 → 按 `created_at / updated_at / version` 重建 `Session`；加载后调用一次 `sweep(settings)` 清理已过期或超 LRU 的记录，再同步删除库中对应行。
- `SessionStore.close()`：释放 `_locks` 与 `_sessions`，关闭连接；**不删库、不删行**。
- `session_store.clear()` 仅保留为测试与内存模式使用；`lifespan` 退出不再调用它。
- 前端「新会话」按钮（含切换语气触发的新建）仅清除本地 `session_id`（同步清理 `localStorage`）与本地视图，**不调用** `POST /api/session/reset`，旧会话保留在服务端与库中；显式删除由会话卡片 `×` 调用 `POST /api/session/reset` 完成。TTL / LRU 回收会同步删除库中行，避免磁盘与内存无限增长。

启动全量加载的上界由 `MAX_SESSIONS`（默认 100）控制；单会话全量历史受 `MAX_HISTORY_CHARS`（默认 48000）与实际轮次约束，总量可控。若未来放宽上限，可改为按 `session_id` 懒加载。

#### `sweep()` 阈值与 LRU 淘汰精确规则

`sweep(settings)` 为纯惰性回收（无后台定时线程），代码位于 `SessionStore.sweep()`，阈值取自 `settings.session_ttl_minutes` 与 `settings.max_sessions`（`config.py` 中均以 `max(1, ...)` 钳制最小值为 `1`）：

| 维度 | 规则 |
|---|---|
| 触发入口 | ① `SessionStore.open()` 启动加载 SQLite 后；② `prepare()` 每次发消息开头（`POST /api/chat`、`/api/chat/stream`）；③ `list_summaries(settings)`（`GET /api/sessions`，前端页面刷新与每轮结束都会请求）。无请求时回收推迟到下一次触发点 |
| 执行顺序 | 先清理 TTL 超时会话，再处理 `MAX_SESSIONS` 数量上限，最后统一 `store.delete_many(removed_ids)` 同步删库并清理孤儿锁 |
| TTL 阈值（`SESSION_TTL_MINUTES`，默认 `30` 分钟） | 判定式为 `now - sess.updated_at > ttl * 60`；`updated_at` 仅在 `commit()` 成功时更新，`get_detail()` / 前端切换查看不更新 |
| LRU 阈值（`MAX_SESSIONS`，默认 `100`） | 当 `len(self._sessions) > max_sessions`（严格大于）时，循环取未锁定会话中 `updated_at` 最小者弹出，直至数量 `<= max_sessions`；排序键是「最近一次对话提交时间」，不是 `created_at` 或「最近点击查看时间」 |
| 并发锁保护 | TTL 与 LRU 两阶段均通过 `_is_locked(sid)` 跳过正在事务中的会话；若 `idle` 候选为空且仍超 `MAX_SESSIONS`，循环 `break` 提前结束，允许瞬时超出上限，下次 `sweep()` 再收敛 |
| 删库与续接影响 | 所有被淘汰 ID 进入 `removed_ids` 经 `store.delete_many()` 执行 `DELETE FROM sessions WHERE id = ?` 物理删行；`open()` 启动时若库中存在已过期/超上限记录，也会立即删除。持有被淘汰 `session_id` 的客户端下次发消息时，`prepare()` 判定其不在 `_sessions` 中而分配新 `sid` 另起会话 |
| 配置生效方式 | `get_settings()` 每次请求重新构建（无缓存），改 `.env` 后下一次 `sweep()` 即生效；进程环境变量优先于 `.env` |

注意区分 `GET /api/sessions?limit=50` 的**展示条数上限**与 `MAX_SESSIONS` 的**存活上限**：前者仅控制接口返回数组长度（默认 50、最大 200），不影响内存与 SQLite 中的会话存活；即使活跃会话数为 100（未触发 LRU），默认拉取也只显示前 50 条。

## 5. 接口契约

### 5.1 配置与环境变量

在 `.env.example` 与 `README.md` 配置表新增两项：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `SESSION_PERSISTENCE` | `disabled` | 设为 `enabled` 开启持久化；`disabled` 时行为与当前内存版完全一致 |
| `SESSION_DB_PATH` | `.data/sessions.db` | SQLite 数据库文件路径（相对项目根目录） |

`Settings` 增加 `session_persistence: bool` 与 `session_db_path: str` 两个字段。

### 5.2 HTTP 与 SSE 契约（不变）

| 项 | 变化 |
|---|---|
| `ChatRequest` | 不变：`message / session_id / tone_id` |
| `POST /api/chat` | 不变：响应仍含 `session_id`、`turn` |
| `POST /api/chat/stream` | 不变：事件类型仍为 `span / phase / delta / reasoning / reset / done / error`；`done.session_id` 语义扩展为「可跨重启续接的会话 ID」 |
| `POST /api/session/reset` | 不变：响应幂等成功，同时删除库中记录 |
| `GET /api/health` | `sessions` 字段新增 `persistence: "sqlite" \| "memory"` 与 `db_path`（仅返回相对路径或文件名，避免暴露本机绝对路径） |

**未知 `session_id` 语义**：沿用 `multi-turn-chat.md` 第 6.1 节——库中查不到时按新会话处理并分配新 ID，通过 `done.session_id` 回传，不返回 404。

### 5.3 构造与测试兼容

```python
class SessionStore:
    def __init__(self, db_path: Path | None = None) -> None:
        ...  # db_path 为 None 时纯内存模式，现有 tests/test_session.py 零改动
```

`server.py` 模块级按 `get_settings()` 构造：

```python
_s = get_settings()
session_store = SessionStore(
    db_path=(ROOT / _s.session_db_path) if _s.session_persistence else None
)
```

CLI（`agent/__main__.py`）不实例化持久化 `SessionStore`。

## 6. 前端改造（`index.html`）

1. **会话 ID 持久化**：`sendChat()` 收到 `done` 后，将 `LIVE_SESSION.sessionId` 写入 `localStorage`（键如 `devflow.session_id`）；页面初始化时读取并作为后续请求携带的 `session_id`。
2. **新会话清理**：点击「新会话」调用 `/api/session/reset` 成功后，同步 `localStorage.removeItem(...)`，再清空本地卡片与轨迹。
3. **状态提示**：`/api/health.sessions.persistence` 为 `sqlite` 时，在会话区元信息处展示短标识 `PERSIST`，便于用户区分重启后续接与新建会话；视觉沿用既有方形硬角铭牌，不新增颜色与圆角。
4. **不变部分**：多轮回执卡、执行流水、`seqOffset` 累加、时间线、Span 详情、暂停/重放与底部统计均不改动。

## 7. 测试与验收要点

现有 `tests/test_session.py` 全部用例须在无参 `SessionStore()` 下继续通过；新增持久化测试（如 `tests/test_session_persistence.py`）：

| 用例 | 预期 |
|---|---|
| 两轮提交后关闭 store 并以同一 `db_path` 重建 | `prepare(sid)` 返回 2 轮历史，`tool_calls` 与 `role=tool` 配对完整 |
| 重启后继续第 3 轮并开启裁剪 | `TurnRecord[start, end)` 与 `messages` 完全对齐，轮号连续为 1/2/3 |
| `prepare` 后 `rollback` | 库中 `version` 与 `messages` 保持上一轮值，无孤立 `user` |
| 写库失败（注入异常） | 内存未变更、锁已释放、下一轮请求可正常执行 |
| `reset(sid)` | 数据库对应行删除，再次 `prepare(sid)` 分配新 ID |
| `sweep()` 触发 TTL / LRU | 超时与最久未更新会话的内存与库中记录同步删除 |
| `lifespan` 退出再进入 | 已提交会话可恢复（`clear()` 不被调用） |
| 损坏的 `messages` JSON 行 | 启动不崩溃，跳过该行并告警，其余会话正常加载 |
| 未知 `session_id` 请求 | 自动新建会话并在 `done.session_id` 回传新 ID，不返回 404 |
| 前端刷新页面后继续提问 | `localStorage` 携带原 `session_id`，回复卡从 `T02` 起，历史上下文正确 |
| 前端「新会话」 | 旧会话保留在服务端与库中，`localStorage` 清除当前引用回到本地首轮草稿态；下次发送分配新 `sid` 落库 |

## 8. 风险与缓解

| 风险 | 缓解 |
|---|---|
| 对话内容落盘带来隐私与合规顾虑 | 默认 `disabled`；`.data/` 加入 `.gitignore`；TTL 与 LRU 强制同步删库；本地监听 `127.0.0.1` |
| 每轮全量覆盖 `messages` JSON 带来的写放大 | 本地单用户、活跃会话总数上限默认 100（`MAX_SESSIONS`）且单会话历史受字符预算约束，写入量可控；如后续成为瓶颈，可改为按轮追加的事件日志 |
| 数据库文件损坏或 schema 演进 | `PRAGMA user_version` 标记版本；单行损坏跳过并告警；schema 变更需提供迁移函数 |
| 多进程 / `--reload` 下并发写冲突 | 明确仅支持单进程；`busy_timeout=1000` 兜底；多 worker 部署须前置改为共享外部存储 |
| 重启后 `session_id` 在前端丢失 | 通过 `localStorage` 持久化并配合 `done.session_id` 回传校正；未知 ID 优雅降级为新会话 |

## 9. 实施顺序

1. 新增 `agent/store.py`：`SQLiteStore`（连接、PRAGMA、`init_schema`、`load_all`、`upsert`、`delete`、`delete_many`、`close`）与 JSON 序列化/容错。
2. `agent/config.py` + `.env.example` + `README.md`：新增 `SESSION_PERSISTENCE`、`SESSION_DB_PATH`，更新 `.gitignore`。
3. `agent/session.py`：`SessionStore(db_path=None)`、`open/close`、`commit` 先写库后替换内存、`reset/sweep` 同步删库；保持 `prepare/rollback/transaction` 接口不变。
4. `agent/server.py`：按配置构造 `session_store`，`lifespan` 改为 `open/close`，`/api/health.sessions` 增加持久化标识。
5. `index.html`：`localStorage` 读写与「新会话」清理、元信息 `PERSIST` 标识。
6. 新增 `tests/test_session_persistence.py`，验证第 7 节全部用例，并回归现有全部测试。

## 10. 面向 L2 事实记忆的扩展点

本方案刻意预留以下四处，使 L2 升级成为纯增量改造（详见对话结论与 `agent-concepts.md` 第 3.4 节）：

1. **统一 DB 模块**：`agent/store.py` 的 `init_schema()` 是唯一建表入口。L2 在同一数据库文件内新增 `memories` 表（`id / content / kind / source_session / pinned / created_at / updated_at`），复用同一连接与容错策略，不需重构数据访问层。
2. **来源会话追溯链**：前端持久化 `session_id`（第 6 节）使 L2 记录 `source_session` 时能够指向真实会话；`TurnRecord` 已含 `created_at` 与轮次，可作为事实时间线依据。
3. **`SessionStore.messages` 保持纯净**：任何记忆注入都沿用 `agent/presets.py` 的「工作副本前置注入、`commit` 前剥离」模式，不写进 `SessionStore.messages`，否则按轮裁剪淘汰旧轮时会连带丢失长期记忆，且 Context Span 的 `payload.input.messages` 将与真实请求体不一致。
4. **`commit` 后异步钩子**：L2 的事实抽取与记忆写入应在 `session_store.commit()` 成功之后触发（如 `asyncio.create_task` 或事件回调），与对话事务解耦；事实抽取失败不得影响本轮已提交回答。SSE 事件类型无需变更，L2 仅新增 `node=memory:recall` 的 `span` 帧，复用 `agent/trace.py` 已预留的 `memory` 类别码。

> L2 详细方案已另起 `tech-design/fact-memory.md`（状态：已实现，2026-12-30），不覆盖本方案。
