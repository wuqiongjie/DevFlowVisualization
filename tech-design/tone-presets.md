# 角色语气切换功能技术方案（配置层：提示词预设）

> 状态：已实现（2026-12-30；共 48 项回归测试全部通过，含 13 项语气专项用例与前端接线静态校验）。定位为**配置层能力**——人工预置若干语气模板，由用户显式选择并在每轮请求中注入 `system` 消息，不属于长期记忆（概念辨析见 `agent-concepts.md` §3.4，长期记忆仍为未实现）。目标是在不破坏 `SessionStore` 历史真源、裁剪算法、工具闭环与轨迹真实性的前提下，让模型按选中项的语气作答。

---

## 1. 目标与范围

### 1.1 目标

1. 提供一组可切换的角色语气预设项，切换后主 Agent 的回复在表达风格上遵循选中项约束。
2. 预设由代码静态维护（`agent/presets.py`），前端从 `/api/health` 拉取元数据渲染选择器，不引入数据库、向量库或 Agent 自学习逻辑。
3. 保持「所有 Span 的 `payload.input` 等于真实发送给 DeepSeek 的请求体」这一可观测性硬约束。

### 1.2 非目标

- 不做用户自定义语气的持久化与跨会话自动生效（那属于长期记忆/偏好记忆，需另起方案）。
- 不做由模型自动分类输入并路由语气的 `Routing`（当前仅支持用户显式选择；自动路由见 §8 演进）。
- 不改变子 Agent 的独立系统提示与摘要输出格式（详见 §2.2）。

---

## 2. 核心架构决策

### 2.1 关键决策：system 消息不进入 `Session.messages`

`SessionStore.commit()` 以 `session.messages = copied` 整体覆盖历史，且 `TurnRecord` 以 `[start, end)` 记录每轮区间，`_trim_history()` 从 `kept[0].start` 切片。若把 `system` 消息写入 `Session.messages`：

- 第 1 轮 `start = 0` 会把 `system` 归入第 1 轮；
- 当第 1 轮被按轮淘汰时，`system` 会被一并裁掉，后续轮次丢失语气约束；
- `commit()` 平移 `start/end` 下标时还需为 `system` 预留偏移，增加裁剪与区间一致性的复杂度。

因此采用**注入与持久化分离**：

| 位置 | 是否含 `system` | 说明 |
|---|---|---|
| `SessionStore.session.messages` | **否** | 仅保留 `user / assistant(tool_calls) / tool` 协议闭环，是持久化真源 |
| `run_agent()` 工作副本 `messages` | **是** | 每轮按当前 `tone_id` 动态前置注入，作为真实请求体发给 DeepSeek |
| `commit` 事件回传的 `messages` | **否** | 剥离 `system` 后交回 `SessionStore.commit()` |
| Context Span `payload.input.messages` | **是** | 与真实请求体逐项一致 |

由此 `SessionStore`、`_trim_history()`、`TurnRecord` 全部零改动，语气切换与上下文裁剪完全解耦。

### 2.2 作用范围：仅主 Agent

主 Agent 的 `system` 消息只影响主循环的表达风格；`delegate_task` 派生的子 Agent 继续使用 `agent/subagent.py` 中各自的 `system`（文档阅读员 / 天气分析员 / 网页研究员）。理由：子 Agent 回传的是结构化事实摘要，注入风格约束会稀释摘要质量与格式稳定性；语气最终由主 Agent 统一组织输出。

---

## 3. 预设数据结构（`agent/presets.py`，新增）

```python
@dataclass(frozen=True)
class TonePreset:
    id: str          # 稳定标识，如 "concise"，用于请求参数与 done 回传
    label: str       # 界面展示名，如 "简洁干练"
    desc: str        # 选择器副标题，一句话说明适用场景
    system: str      # 注入的 system 消息内容；id="default" 时为空串，不注入
```

约定：

1. `TONE_PRESETS` 为 `dict[str, TonePreset]`，默认包含 6 项：

| `id` | `label` | 表达风格约束要点 |
|---|---|---|
| `default` | 标准作业 | 不注入 `system`，保持现有回答行为（向后兼容基线） |
| `concise` | 简洁干练 | 短句、要点式、不寒暄、不重复用户问题 |
| `formal` | 正式公文 | 严谨书面语、结构化分段、避免口语与情绪化措辞 |
| `friendly` | 亲和讲解 | 温和易懂、适度解释术语、必要时用类比 |
| `skeptical` | 审慎复核 | 先给前提与风险、显式标注不确定性、区分事实与推断 |
| `industrial` | 工业调度 | 贴合站点工业控制台语境的作业回执式表述，简短、编号化 |

2. 每条 `system` 文本统一包含一条边界声明：**「只调整语言表达风格，不改变事实准确性、工具调用规则、安全约束与输出结构」**，防止语气指令覆盖工具 schema 或诱发幻觉。
3. `resolve_tone(tone_id: str | None, default_id: str = DEFAULT_TONE_ID) -> TonePreset | None`：
   - `tone_id` 为空或解析为 `default` → 返回 `None`（不注入 `system`）；
   - 未知 `tone_id` → 回退到 `default` 并返回 `None`，不抛 4xx（与未知 `session_id` 的处理策略一致）；
   - 有效预设 → 返回对应 `TonePreset`。
4. 预设由代码维护，不接受用户自由传入 system 文本，杜绝提示注入面；若未来开放自定义，需另加长度上限与白名单审核。

---

## 4. 服务端改造

### 4.1 配置（`agent/config.py`）

`Settings` 新增 `default_tone_id: str`，读取 `DEFAULT_TONE_ID`，默认 `"default"`；不写入 `.env` 时行为与现状完全一致。

### 4.2 执行引擎（`agent/runner.py`）

`run_agent()` 签名新增关键字参数 `tone_id: str | None = None`：

```python
async def run_agent(
    message: str,
    mcp: MCPManager | None = None,
    *,
    history: list[dict[str, Any]] | None = None,
    turn: int = 1,
    context_meta: dict[str, Any] | None = None,
    tone_id: str | None = None,
) -> AsyncIterator[tuple[str, dict[str, Any]]]:
```

核心改动（当前 `runner.py:645-646`）：

```python
preset = resolve_tone(tone_id, s.default_tone_id)
base_history = list(history or [])
system_part: list[dict[str, Any]] = (
    [{"role": "system", "content": preset.system}] if preset is not None else []
)
messages: list[dict[str, Any]] = [*system_part, *base_history, {"role": "user", "content": message}]
```

`commit` 事件剥离 `system`（当前 `runner.py:673-677`）：

```python
persist_messages = [m for m in loop_result["messages"] if m.get("role") != "system"]
yield ("commit", {..., "messages": persist_messages})
```

Context Span（当前 `runner.py:237-254`）同步调整：

- `title` 由「`{history_len} 条历史 + 1 条 user 消息 + {len(schemas)} 个工具`」改为「`{has_system 条 system 语气 + }{history_len} 条历史 + 1 条 user 消息 + {len(schemas)} 个工具`」（无语气时文案不变）；
- `desc` 与 `payload.output` 追加当前语气标签（如「语气预设：简洁干练（concise）」）；
- `payload.input.messages` 继续使用 `_visible_messages(messages)`，天然包含注入的 `system`，无需改动；
- `history_len` 口径保持为历史条数，不受 `system` 影响；`ctx` 字段的「`{len(messages)} 条消息`」为含 `system` 的真实请求消息数，保持真实。

`user` Span 使用 `messages[-1]["content"]`，因 `system` 位于最前，取值不受影响。

### 4.3 服务与接口（`agent/server.py`）

| 位置 | 改动 |
|---|---|
| `ChatRequest`（`:46`） | 新增 `tone_id: str \| None = None` |
| `_chat_events()`（`:63`） | 新增 `tone_id` 参数，透传给 `run_agent(..., tone_id=tone_id)`；在 `done` 中注入 `tone_id: resolved_id`（实际生效值，未知 ID 回退后为 `"default"`） |
| `chat()` / `chat_stream()`（`:140` / `:196`） | 传入 `req.tone_id`；非流式响应顶层新增 `tone_id` |
| `GET /api/health`（`:120`） | 新增 `tones: [{"id", "label", "desc"}]` 与 `default_tone_id`，供前端渲染选择器；不暴露完整 system 文本 |

`_chat_events` 的 `finally` 事务回滚、按 `session_id` 加锁与 SSE 断连释放逻辑均不变。

### 4.4 切换语义：切换语气时重置会话

语气是整段会话的输出契约。若在保留旧历史的会话中切换语气，上下文里仍存在旧语气的 `assistant` 回答，会稀释新语气的实际效果并造成轨迹语义混杂。因此采用明确策略：

- **前端切换 `tone_id` 时，若当前已有会话（`sessionId` 非空或已产生轮次），自动调用 `POST /api/session/reset` 并清空本地轨迹与 `session_id`**；
- 正在执行（`state.busy`）时禁用语气选择器，避免请求中途切换；
- 后端不做隐式 reset：服务端仍按每次请求携带的 `tone_id` 执行，保持无状态与可单测；前端也允许通过「新会话」以外的路径（如直接调 API）在同会话内变更 `tone_id`，此时 Context Span 会如实显示当前语气，由调用方自行负责语义一致性。

---

## 5. 前端改造（`index.html`）

1. **状态扩展**：`LIVE_SESSION` 新增 `toneId: 'default'`；页面初始化时从 `/api/health.tones` 加载预设列表，失败则仅保留「标准作业」一项，不影响主流程。
2. **选择器**：置于输入区上方「新会话」行附近，沿用 `design-contract.md` 的硬角方形控件与安全黄描边，不新增圆角、光晕或状态色；间距取 48px 钢架参考线的整数倍。切换时触发 §4.4 的重置逻辑，并在占位提示中给出「已切换语气并重置会话」反馈。
3. **请求载荷**：`sendChat()` 的 `JSON.stringify`（当前 `index.html:1307`）增加 `tone_id: LIVE_SESSION.toneId`；收到 `done` 后以 `data.tone_id` 校正本地状态（应对未知 ID 回退）。
4. **回执铭牌**：多轮回复卡顶部状态栏增加 `TONE` 短名铭牌，便于将语气选择与回答、轨迹对照。
5. **待机快捷预设**：现有 4 个快捷预设（TOOL / MCP / MCP+TOOL / SUBAGENT）是「填入输入框」的提问示例，与语气预设属不同维度，保持独立、不合并。

---

## 6. 接口契约汇总

| 项 | 定义 |
|---|---|
| `ChatRequest` | `message: str` + `session_id: str \| None = None` + `tone_id: str \| None = None` |
| `POST /api/chat` | 响应新增 `tone_id: str`；其余字段不变 |
| `POST /api/chat/stream` | `done` 事件新增 `tone_id: str`；SSE 事件类型不变 |
| `GET /api/health` | 新增 `tones: list[{id, label, desc}]`、`default_tone_id: str` |
| `DEFAULT_TONE_ID` | 环境变量，默认 `"default"`；仅影响未显式传 `tone_id` 的请求 |
| `run_agent()` | 新增 `tone_id` 关键字参数；CLI 可选 `--tone <id>` |

向后兼容：不传 `tone_id` 时无 `system` 消息，所有既有接口与轨迹表现与现状逐字一致。

---

## 7. 测试与验收要点

| 用例 | 预期 |
|---|---|
| 不传 `tone_id` | `Context Span.payload.input.messages` 无 `system`；回答与现状一致 |
| 传 `tone_id=concise` | `messages[0]` 为对应 `system`；回答明显更精简；`done.tone_id == "concise"` |
| 传未知 `tone_id` | 回退默认、不报错；`done.tone_id == "default"`；Context Span 无 `system` |
| 同一 `tone_id` 连续多轮 | 每轮请求均注入 `system`；`Session.messages` 不含 `system`；`TurnRecord` 区间无偏移 |
| 开启裁剪并淘汰第 1 轮 | 后续轮次仍注入 `system`，语气约束不随历史淘汰而丢失 |
| 工具调用 / 子 Agent 委派 | 语气仅作用于主回复表达；工具 schema、闭环与子摘要格式不受影响 |
| 主动切换语气 | 前端 reset 后首轮请求仅含新 `system` + 本轮 `user`，无旧语气历史 |
| API 报错 / SSE 断连后重试 | 会话回滚，`system` 不残留在历史中 |
| 轨迹真实性 | Context Span 的 INPUT 与实际发往 DeepSeek 的 `messages` 逐项一致 |

---

## 8. 风险与后续演进

| 风险 / 约束 | 缓解 |
|---|---|
| `system` 每轮重发约 100–200 字，轻微增加 token 与 `¥` 费用 | 计入真实计量并在 Context Span 体现，不做隐藏；预设文本保持精简 |
| 过强的语气指令可能压制事实性或工具调用 | 所有预设统一附加「仅调整表达风格」边界声明；不开放自由 system 输入 |
| 切换语气与保留历史存在语义冲突 | 前端切换即 reset，明确隔离不同语气的会话 |
| 语气选择由人显式驱动，不具备记忆能力 | 符合配置层定位；若后续需 Agent 自动习得用户偏好，另起 `tech-design/tone-memory.md`，与 `session-persistence.md` 区分 |

演进方向：若要从「显式选择」升级为「按输入自动路由语气」，可在 `server.py` 之前增加轻量分类调用（`Routing` 范式），但仍属配置层，不构成长期记忆；只有引入跨会话偏好提取、持久化与按需检索注入，才进入长期记忆范畴。

---

## 9. 实施顺序

1. 新增 `agent/presets.py`，并在 `agent/config.py` 增加 `default_tone_id`。
2. 改造 `agent/runner.py`：前置注入 `system`、`commit` 剥离、Context Span 文案与 `done` 回传准备。
3. 改造 `agent/server.py`：`ChatRequest.tone_id`、事件透传、`done.tone_id`、`/api/health.tones`。
4. 改造 `index.html`：拉取预设、语气选择器、切换 reset、`tone_id` 传参、回复卡铭牌。
5. `agent/__main__.py` 可选支持 `--tone`。
6. 按 §7 逐项验收，同步更新 `agent-concepts.md` §4、`features.md` 与 `.env.example`。

---

## 10. 实现核对

| 文件 | 落地内容 |
|---|---|
| `agent/presets.py`（新增） | 6 项 `TonePreset`、`resolve_tone` / `resolved_tone_id` / `tone_catalog` |
| `agent/config.py` | `default_tone_id` 与 `DEFAULT_TONE_ID`，未知值回退 `default` |
| `agent/runner.py` | `tone_id` 入参、前置注入 `system`、`commit` 剥离、Context Span 标注、`done.tone_id` |
| `agent/server.py` | `ChatRequest.tone_id`、非流式 `tone_id`、`done.tone_id`、`/api/health.tones` 与 `default_tone_id` |
| `agent/__main__.py` | `--tone` 参数与统计摘要 `tone=` |
| `index.html` | 语气选择器、会话参数行、切换即 reset、`tone_id` 传参、`done` 校正与回复卡 `TONE` 铭牌 |
| `.env.example` | `DEFAULT_TONE_ID` 模板项 |
| `tests/test_tone_presets.py`（新增） | 13 项专项回归：预设解析/边界、默认不注入、未知回退、裁剪后保留 system、工具闭环、多轮无污染、health 元数据、SSE done、切换 reset、前端接线 |
| `tests/test_chat_integration.py` | `_fake_runner` 桩签名同步 `tone_id=None` |
