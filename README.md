# DevFlowVisualization

Agent 执行流程可视化站点 + Python 单次聊天 Agent。左侧会话终端输入一条消息，右侧以统一 Span/Event 模型实时展示执行流水、时间线与 Span 详情；同时内置 4 条 demo 会话用于离线预览。

当前真实 Agent 为**单次对话 + 天气工具调用**：只发送当前一条 user 消息，无历史上下文、无记忆；模型可通过 OpenAI 函数调用协议调用 `get_weather` 获取指定城市的天气实况与未来 3 天预报，再基于工具结果生成回答，并通过 SSE 流式返回执行轨迹、回答与真实 token 用量。

Span 详情检查器除模型、token、费用、耗时外，还展示每个事件的 **INPUT / OUTPUT 载荷**（可展开、复制）：LLM 节点列出实际发给 DeepSeek 的请求体（model、messages、tools、thinking、stream）与决策/回答文本，工具/上下文/记忆等节点列出对应入参与返回内容；流式回答过程中 OUTPUT 随增量实时刷新。内置 demo 同样具备完整载荷，可通过 `#S01` 直达会话、`#S01-5` 直达指定 Span。

## 环境要求

- Python 3.10+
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

启动后浏览器访问 **http://127.0.0.1:8000**，在左侧输入框输入问题并按 Enter（Shift+Enter 换行）即可，例如「北京今天天气怎么样？」。底部选择器可切换回 4 条 demo 会话，或重放刚完成的真实执行链路。

不启动服务也可以直接双击打开 `index.html` 查看 demo；此时前端会尝试访问 `http://127.0.0.1:8000` 获取真实对话能力。

## 天气查询工具

| 项 | 说明 |
|---|---|
| 工具名 | `get_weather(city: string)`，向模型声明为 OpenAI function calling schema |
| 数据源 | Open-Meteo 地理编码 + 预报接口，免费、无需额外密钥（需可访问外网） |
| 返回内容 | 城市与行政区、时区、观测时间、当前天气现象/气温/体感温度/湿度/风速，以及未来 3 天天气现象、最高/最低温与降水概率 |
| 轨迹展示 | 工具事件 `node=tool:weather`、`kind=tool`，INPUT 为模型给出的城市参数，OUTPUT 为结构化天气 JSON；结果回填后进入第 2 圈推理 |
| 边界 | 最多 2 轮工具调用；城市查不到或接口失败时返回 `ok=false`，由模型向用户解释，不会中断整个请求 |

## 命令行单次对话

```bash
python -m agent "北京今天天气怎么样？"
```

打印工具调用记录、回答及模型、圈数、工具名、输入/输出 token、估算费用。

## 常用配置（.env）

| 变量 | 默认值 | 说明 |
|---|---|---|
| `DEEPSEEK_API_KEY` | 空（必填） | DeepSeek 密钥，不写入代码，`.env` 已加入 `.gitignore` |
| `DEEPSEEK_BASE_URL` | `https://api.deepseek.com` | OpenAI 兼容接口地址 |
| `DEEPSEEK_MODEL` | `deepseek-flash` | 模型名（旧名 `deepseek-chat` / `deepseek-reasoner` 已停用） |
| `DEEPSEEK_THINKING` | `disabled` | 设为 `enabled` 可开启思考链并在 Span 详情展示 `reasoning_content` |
| `DEEPSEEK_REASONING_EFFORT` | `low` | 思考强度，仅思考模式开启时生效 |
| `WEATHER_TIMEOUT` | `10` | 天气查询单次 HTTP 超时（秒） |
| `HOST` / `PORT` | `127.0.0.1` / `8000` | 服务监听地址与端口 |
| `DEEPSEEK_PRICE_*` | `deepseek-flash` 峰谷价 | 人民币 / 百万 token 单价，可按账号协议价覆盖 |

## HTTP 接口

| 方法与路径 | 说明 |
|---|---|
| `GET /` | 托管 `index.html` |
| `GET /api/health` | 返回密钥是否已配置、当前模型与已注册工具列表 |
| `POST /api/chat` | 非流式单次对话，返回 `answer`、`usage`、`cost_cny`、`events`、`loops`、`tools` |
| `POST /api/chat/stream` | SSE 流式对话，事件类型：`span`（按 `seq` 更新，含 `payload.input` / `payload.output`）、`delta`、`reasoning`、`reset`、`done`、`error` |

请求体统一为 `{"message": "你的问题"}`。`.env` 在每次请求时读取，保存后无需重启服务即可生效。

## 目录结构

```text
index.html           # 单文件前端：会话终端 + 执行流水 + 时间线 + Span 详情 + 底部控制条
design-contract.md   # 视觉与交互设计契约（视觉 token 唯一入口）
agent/
  config.py          # 环境变量与 .env 读取
  deepseek.py        # DeepSeek Chat Completions 客户端（流式/非流式 + tool_calls）
  tools.py           # 天气查询工具（Open-Meteo）与 OpenAI 函数调用 schema
  runner.py          # 单次对话 + 工具调用执行循环与统一事件流
  trace.py           # 统一 Event/Span 构造与费用估算
  server.py          # FastAPI 路由与 SSE 服务
  __main__.py        # 命令行入口
requirements.txt     # Python 依赖
.env.example         # 配置项模板
```

视觉约定与自检项见 `design-contract.md`。
