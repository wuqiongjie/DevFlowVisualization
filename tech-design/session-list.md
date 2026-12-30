# 会话列表功能技术方案（选项一：仅恢复左侧对话）

> 状态：已实现。在既有 `SessionStore` 与 `POST /api/chat/stream` 协议之上增加会话枚举、切换与删除入口；不引入 Trace 持久化，切换历史会话时右侧执行流水清空并明确标注「历史会话无轨迹存档」。已实现能力清单见 `features.md`，接口说明见 `README.md`，视觉规范见 `design-contract.md`。

## 1. 目标与范围

1. 用户可在左侧会话窗看到服务端当前活跃会话列表，按最近更新排序，支持点选切换、删除与新建会话。
2. 切换或刷新页面后，左侧多轮对话卡片从服务端 `TurnRecord` 重建，后续提问自动续接所选 `session_id`。
3. 保持现有 SSE 事件契约、`ChatRequest` 与会话事务语义不变。

**非目标**：不持久化执行轨迹（Span 事件），因此历史会话右侧执行流水 / 时间线 / Span 详情不可回看；不支持会话重命名、跨用户隔离与会话搜索。

## 2. 现状约束

| 位置 | 现状 | 对方案的影响 |
|---|---|---|
| `agent/session.py` | `Session` 含 `id / messages / turns / created_at / updated_at / version`；`TurnRecord` 已保存 `user / answer / usage / cost_cny / loops / tools / created_at` | 列表与左侧卡片重建所需数据齐备，无需新增存储字段或数据库迁移 |
| `agent/store.py` | SQLite `sessions` 表（可选开启）仅存 `Session` 序列化记录 | 开启持久化时列表可跨重启恢复；默认内存模式重启后列表为空 |
| `index.html` | `localStorage['devflow.session_id']` 仅保存单个 ID；`EVENTS` 只在浏览器内存 | 刷新或切换必须主动拉取详情重建左侧卡片，否则出现「左侧空态、模型却带历史」的错位 |
| `features.md` 第 10 节 | Trace 持久化未实现 | 选择「仅恢复左侧对话」作为一期范围，并在 UI 明示无存档 |

## 3. 后端接口

`SessionStore` 新增只读方法（禁止路由直接访问私有 `_sessions`）：

- `title_of(session, limit=32)`：取首轮 `user` 折叠空白并截断至 32 字加省略号；空会话返回 `空会话`。无模型调用、无字段迁移。
- `list_summaries(settings, limit=50)`：传入 `settings` 时先 `sweep()` 惰性回收，再按 `(updated_at, created_at)` 倒序截取；返回摘要数组，不含 `messages` 与工具载荷。
- `get_detail(sid)`：返回摘要 + 逐轮展示记录（仅 `turn / user / answer / usage / cost_cny / loops / tools / created_at`，不暴露内部 `[start, end)` 区间与 `messages`）；不存在返回 `None`。

| 方法与路径 | 响应 | 说明 |
|---|---|---|
| `GET /api/sessions?limit=50` | `{ sessions: [...], active, max, ttl_minutes, persistence, db_path }` | `limit` 范围 1–200；条目含 `id / title / turns / cost_cny / tokens_in / tokens_out / created_at / updated_at / busy` |
| `GET /api/sessions/{session_id}` | 同上单条摘要 + `turns: [...]` | 未知或已回收 ID 返回 404，与 `/api/chat` 未知 ID 自动新建区分 |
| `POST /api/session/reset` | 保持原契约 | 删除会话，幂等成功；列表与详情同步收敛 |

## 4. 前端设计（`index.html`）

### 4.1 布局与视觉

会话列表置于 `.app` 底部、`.workspace` 与 `.controlbar` 之间，为**底部通栏横向会话带**（`.session-dock`，内部 1440px 居中），与左侧 360px Agent 聊天窗完全分离，不新增独立列；100vh 无页面滚动，列表仅横向滚动。≤768px 隐藏固定头区的标题文字、卡片宽收至 180px。

固定头区含 `SESS` 黄底铭牌 + `会话列表` + `数量 / 上限` + `＋ 新会话`；条目为 220px 宽硬角卡片，上行两位序号、标题（单行省略）与行尾删除按钮，下行 `T0N · ¥累计费用`；选中态为左侧 3px 安全黄竖条 + `--accent-soft`，沿用 `design-contract.md` 既有 token，无新圆角与光晕。

### 4.2 状态与流程

```text
启动：initLive() → 并行 GET /api/health、GET /api/sessions
  ├─ 列表拉取成功且 localStorage 的 session_id 仍在列表中 → GET /api/sessions/{id} 重建左侧卡片 + 高亮
  └─ 不在列表中 → 清除失效 session_id，展示待命空态
  （列表接口失败时保留本地 session_id，不误清除）

切换：点击条目 / Enter / Space → busy 时禁用
  → GET /api/sessions/{id}（404 时刷新列表）
  → stopTimer() → 清空 EVENTS / turns / eventsByTurn
  → 用 detail.turns 重建 LIVE_SESSION.turns（含 tools / usage / cost_cny）
  → 写入 sessionId 与 localStorage → state.historyNotice = '历史会话无轨迹存档 · 新提问将重新记录执行流水'
  → initLive() 渲染 → 下一轮 sendChat() 自动携带 session_id

新建（resetSession）：不调后端删除接口 → 本地 sessionId 置空并 saveSessionId(null) → 清空本地卡片与轨迹并 initLive() → 刷新列表选中态（原会话保留在服务端与 SQLite，下次发消息由服务端分配新 ID）
删除（deleteSession）：POST /api/session/reset → 若命中当前会话则清空本地卡片与轨迹并 initLive() → 刷新列表
对话完成：sendChat() finally 中刷新列表，标题随首轮提问自动出现
```

- 左侧历史卡片统计回执通过 `historyTurnStats()` 还原：`TurnRecord.tools` 区分 `delegate_task` / `fs_*`+`fetch` / 内置工具，token 与费用取自 `usage` / `cost_cny`；当前会话已归档事件存在时仍优先用 `turnStats(events, loops)` 精确统计。
- 右侧执行流水空态显示 `state.historyNotice`，时间线与 Span 详情保持各自空态；发送新消息时清空提示并重新开始记录。
- 切换语气：调用 `resetSession()` 保留旧会话并另开新会话（清空本地引用与轨迹），既避免同一会话内语气混杂，也不再误删历史会话；显式删除统一由会话卡片的 `×` 按钮调用 `deleteSession(sid)` 完成。

## 5. 兼容性与风险

| 风险 | 处理 |
|---|---|
| 列表接口失败被误判为会话失效 | `refreshSessionList()` 返回布尔值，启动恢复仅在成功时清除失效 ID |
| 标题来自用户输入导致 XSS | 前端统一经 `esc()` 转义后再插入 `innerHTML` |
| 内存模式下服务重启导致列表为空 | 与现有内存会话语义一致；需跨重启保留列表时开启 `SESSION_PERSISTENCE=enabled` |
| 长会话列表与 TTL/LRU 回收 | 列表 `limit` 上限 200、默认 50（仅限制返回条数）；会话存活上限由 `MAX_SESSIONS`（默认 100，最小 1）控制，超出后按 `updated_at` 最旧优先（最久未提交新对话，非最近最少查看）LRU 淘汰；空闲超时由 `SESSION_TTL_MINUTES`（默认 30 分钟）控制。`sweep()` 在启动 `open()`、`prepare()` 与 `GET /api/sessions` 列表查询时惰性执行，跳过持锁执行中的会话，并同步物理删除 SQLite 对应行（详见 `README.md`「会话回收阈值」与 `tech-design/session-persistence.md` §4.4） |
| 历史轨迹不可回看 | UI 明确标注「历史会话无轨迹存档」；如需完整回看，后续另起 Trace 持久化方案，不覆盖本方案 |

## 6. 测试与验收

新增 `tests/test_session_list.py` 与 `tests/frontend_session_list_check.mjs`，覆盖：

- 标题派生（首轮提问、空白折叠、超长省略、空会话）；
- 摘要按 `updated_at` 倒序、`limit` 生效、不返回 `messages`；
- 详情仅返回展示字段、未知 ID 404；
- `busy` 标记、TTL 回收后列表同步收敛；
- 前端 DOM 桩：启动恢复、切换重建左侧卡片、右侧无存档提示、删除与新建联动。

运行：`SESSION_PERSISTENCE=disabled python -m unittest discover -s tests -p "test_*.py" -q`（用户在 `.env` 中开启持久化时，未调用 lifespan 的集成测试需显式覆盖为 `disabled`）。
