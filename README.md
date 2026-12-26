# OpsAgent · 本地运维与安全日志分析助手

基于 **ReAct 循环 + 只读工具注册表 + SSE 流式界面** 的本地运维 / 安全日志分析控制台。
纯 Python 3.14 标准库实现，零第三方依赖，所有推理与数据都留在本机。

## 演示预览

![OpsAgent Demo](docs/demo/ops-agent-demo.gif)

- 高清视频：[ops-agent-demo.mp4](docs/demo/ops-agent-demo.mp4)（`1280×800`，约 20 秒）
- 静态截图：[ops-agent-preview.png](docs/demo/ops-agent-preview.png)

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

## 测试

```powershell
python -m unittest discover -s tests -v
```

测试全部使用 `unittest` + `unittest.mock` + `tempfile`，**不依赖真实 LLM 或网络**：
覆盖告警解析、报告生成、路径穿越拦截、工具超时、ReAct 多步事件序列、SQLite 持久化、
`<think>` / `<tool_call>` 兜底解析、`max_steps` 上限，以及 Web 路由与 SSE 帧内容。

语法自检：

```powershell
python -m py_compile app.py web/__init__.py web/server.py
```
