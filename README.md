# OpsAgent · 本地运维与安全日志分析助手

基于 **ReAct 循环 + 只读工具注册表 + SSE 流式界面** 的本地运维 / 安全日志分析控制台。
纯 Python 3.14 标准库实现，零第三方依赖，所有推理与数据都留在本机。

## 演示预览

![OpsAgent Full Demo](docs/demo/ops-agent-full-demo.gif)

- 完整四幕演示（启动服务 → Sample 告警分析 → 热切换外部网关 API Key → EDR Webhook 推送与研判）：
  [ops-agent-full-demo.mp4](docs/demo/ops-agent-full-demo.mp4)（`1280×800`，约 67 秒）｜[静态截图](docs/demo/ops-agent-full-preview.png)
- 轻量单轮演示（仅 Sample 分析）：
  [ops-agent-demo.mp4](docs/demo/ops-agent-demo.mp4)（约 20 秒）｜[GIF](docs/demo/ops-agent-demo.gif)

## 架构

```
浏览器 (web/static)  ──fetch/SSE──▶  web/server.py (http.server)
                                            │
                                            ▼
                                   agent/engine.py  ReAct 循环
                                     │            │
                          ┌──────────┘            └───────────┐
                          ▼                                   ▼
              agent/llm_client.py                    agent/tools/*  ToolRegistry
              (OpenAI 兼容 /v1)                       (只读、路径白名单)
                          │                                   │
                          └──────────▶ agent/storage.py ◀──────┘
                                       SQLite 会话 / 消息 / 工具调用
```

- **ReAct 循环**：模型先输出 `Thought` 与 `Tool Call`，引擎执行工具并把 `Observation` 回灌，
  直到模型给出最终答复；`max_steps` 限制最大步数，避免无限工具循环。
- **工具注册表**：统一登记工具名、描述、JSON Schema 与超时时间，同时向模型暴露 OpenAI 函数调用格式。
- **SSE 界面**：`POST /api/chat` 以 `text/event-stream` 逐帧推送 `session` / `thought` /
  `tool_call` / `tool_result` / `answer` / `done` / `error` 事件，前端边收边渲染。
- **持久化**：每个会话、消息与工具调用记录都落在 SQLite，刷新页面可回看历史。

## 快速开始

1. 启动本地模型服务（默认读取 `D:\workspace\tools\llm\models\Qwen3.5-9B-Q4_K_M.gguf`）：

   ```powershell
   powershell -ExecutionPolicy Bypass -File .\start_llm.ps1
   ```

   模型或可执行文件路径不同时，用 `-ModelPath` / `-ServerExe` 覆盖。

2. 启动控制台：

   ```powershell
   python app.py
   ```

   浏览器打开 <http://127.0.0.1:8090>。可选参数：`--port 8090`、`--config config.toml`。

3. 配置项见 `config.toml`：`[llm]` 连接参数、`[agent]` 步数与允许目录、`[server]` 监听地址与数据库路径。
   相对路径均相对项目根目录解析。

## 工具列表

| 工具 | 作用 |
| --- | --- |
| `parse_security_alerts` | 解析 JSONL / CSV 告警与查杀日报，输出类型、等级、状态分布、TOP 主机、违规外联与未闭环项 |
| `generate_incident_report` | 将统计结果格式化为 Markdown 值班 / 事件报告（纯字符串处理，不落盘） |
| `inspect_system_health` | 只读采集系统平台、Python 版本、磁盘占用与 CPU / 内存 / TOP 进程 |
| `search_local_files` | 在允许目录内按文件名与文本内容检索，返回文件、行号与片段 |
| `read_log_tail` | 读取允许目录内文件末尾若干行，支持正则过滤 |

## 安全边界

- **严格只读**：所有工具不写文件、不改系统状态，仅做读取与统计。
- **路径白名单**：`allowed_roots`（默认 `sample_data`、`logs`）之外的文件一律拒绝访问，
  `../` 穿越、绝对路径越界都会被拦截并返回 `ok=false`。
- **本地运行**：服务默认仅监听 `127.0.0.1`，模型与数据不出本机。
- **不编造事实**：系统提示要求结论必须来自工具返回的可验证数据，缺失时明确说明。
- 工具执行带超时保护，超时或异常统一以 `{"ok": false, "error": ...}` 返回，不会拖垮会话。

## 模型切换（本地模型 / 公司网关）

支持在**本地 llama.cpp 模型**与**公司网关 / 任意 OpenAI 兼容 API**之间切换：

1. **控制台界面热切换（推荐）**：点击左侧「模型 / 网关」→ `切换 / 配置`，选择 `公司网关 / API Key`，填入 Base URL、API Key 与模型名后点击「保存并检测」。
   - **安全机制**：API Key **仅保存在当前服务运行内存中**，不写入 `config.toml`，不回传明文（仅返回脱敏值如 `sk-***7890`），也不进入 Git。
2. **启动环境变量覆盖**：在启动 `python app.py` 前注入以下环境变量（优先级高于 `config.toml`）：
   - `OPS_AGENT_LLM_PROVIDER`：`local` 或 `gateway`
   - `OPS_AGENT_LLM_BASE_URL`：如 `https://gateway.company.com/v1`
   - `OPS_AGENT_LLM_API_KEY`：网关分配的 API Key
   - `OPS_AGENT_LLM_MODEL`：目标模型 ID
   - `OPS_AGENT_LLM_TEMPERATURE`：采样温度（`0.0–2.0`）
   - `OPS_AGENT_LLM_TIMEOUT`：请求超时秒数

部分企业网关仅开放 `/chat/completions` 而不开放 `/models`；在 `gateway` 模式下遇到 `/models` 返回 `404/405` 会自动按配置模型视为就绪，遇到 `401/403` 则明确提示 API Key 鉴权失败。

## EDR / SIEM 告警接入（Webhook）

提供轻量级对外告警接收接口，将天擎 / 亚信 / SIEM 等平台推送的告警落盘到白名单目录 `logs/ingested/<source>_YYYYMMDD.jsonl`，随后可直接通过对话或控制台一键分析：

- **启用鉴权**：设置环境变量 `OPS_AGENT_INGEST_TOKEN`（未配置时默认拒绝写入并返回 `403`）。
- **推送接口**：`POST /api/ingest/alerts?source=<来源名>`
  - 支持 `Authorization: Bearer <YOUR_INGEST_TOKEN>` 或 `X-API-Key: <YOUR_INGEST_TOKEN>` 鉴权。
  - 支持三种 JSON 请求体：单条告警对象、告警数组，或含 `alerts`/`events`/`data`/`records` 的包装对象。
- **清单查询**：`GET /api/ingest/files`（前端侧栏点击「EDR 接入」可查看文件列表并一键发起分析）。

示例（请将 `<YOUR_INGEST_TOKEN>` 替换为实际 Token）：

```powershell
$env:OPS_AGENT_INGEST_TOKEN = "<YOUR_INGEST_TOKEN>"
curl.exe -X POST "http://127.0.0.1:8090/api/ingest/alerts?source=tianqing" `
  -H "Authorization: Bearer <YOUR_INGEST_TOKEN>" `
  -H "Content-Type: application/json" `
  -d '{"alerts":[{"host":"KM-IV-PC099","ip":"10.12.34.99","alert_type":"违规外联","severity":"高","status":"未闭环","detail":"检测到手机热点外联"}]}'
```

## 测试

```powershell
python -m unittest discover -s tests -v
```

测试全部使用 `unittest` + `unittest.mock` + `tempfile`，**不依赖真实 LLM 或网络**（共 51 项单测）：
覆盖告警解析、报告生成、路径穿越拦截、工具超时、ReAct 多步事件序列、SQLite 持久化、
`<think>` / `<tool_call>` 兜底解析、`max_steps` 上限、Web 路由与 SSE 帧内容，
以及多模型 / 公司网关热切换（脱敏与鉴权）与 EDR Webhook 端到端集成测试。

语法自检：

```powershell
python -m py_compile app.py agent/__init__.py agent/llm_client.py agent/ingest.py web/__init__.py web/server.py
```

## 更新记录

- **2026-12-26**：
  - 新增**模型 / 公司网关热切换**（`GET/POST /api/llm/config` + 环境变量 `OPS_AGENT_LLM_*` + 控制台配置弹窗），支持在本地 `llama.cpp` 与公司 OpenAI 兼容网关之间免重启切换；API Key 仅存运行内存并脱敏展示，不落盘不进 Git。
  - 新增 **EDR / SIEM 告警 Webhook 接入**（`POST /api/ingest/alerts`、`GET /api/ingest/files`、`agent/ingest.py`），支持 `Bearer` / `X-API-Key` 鉴权、来源名消毒与 `logs/ingested/` 安全落盘，并在控制台提供已接入文件列表与一键发起分析。
  - 补齐 `tests/test_enterprise.py`（总单测提升至 51 项）及四幕全量交互演示视频与零密钥录制脚本。
