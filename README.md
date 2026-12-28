# OpsAgent · 本地运维与安全日志分析助手

基于 **ReAct 循环 + 只读工具注册表 + SSE 流式界面** 的本地运维 / 安全日志分析控制台。
v0.2.1 使用 Python **3.11+** 标准库和原生 HTML、CSS、JavaScript。运行服务无需安装第三方包。

**v0.2.1 收口版请使用 `main` 分支。** 已发布的 `v0.2.1` 标签保留原提交 `12c3cf8`。本分支另外补齐了 Webhook 重复键检查，以及跨页面、服务重启后的模型发送目标确认。

历史版本 [v0.2.0 验收报告与升级注意事项](docs/v0.2.0-acceptance.md)

默认使用本机模型。**切换到外部 HTTPS 网关后，当前消息、近期对话和工具返回的日志片段会发往该网关。** 详见「安全边界与数据外发」。

## 演示预览

![OpsAgent Full Demo](docs/demo/ops-agent-full-demo.gif)

- 完整四幕演示（启动服务 → Sample 告警分析 → 热切换外部网关 API Key → EDR Webhook 推送与研判）：
  [ops-agent-full-demo.mp4](docs/demo/ops-agent-full-demo.mp4)（`1280×800`，约 62 秒）｜[静态截图](docs/demo/ops-agent-full-preview.png)
- 轻量单轮演示（仅 Sample 分析）：
  [ops-agent-demo.mp4](docs/demo/ops-agent-demo.mp4)（约 20 秒）｜[GIF](docs/demo/ops-agent-demo.gif)

## 架构

```
浏览器 (web/static)  ──fetch/SSE──▶  web/server.py (http.server)
                                            │  访问控制 / 限流 / 脱敏
                                            ▼
                                   agent/engine.py  ReAct 循环
                                     │            │
                        ┌────────────┘            └───────────┐
                        ▼                                   ▼
              agent/llm_client.py                    agent/tools/*  ToolRegistry
              (OpenAI 兼容 /v1 或本地模型)            (只读、路径白名单)
                        │                                   │
                        └──────────▶ agent/storage.py ◀──────┘
                                     SQLite 会话 / 回合 / 消息 / 工具调用
                                     (默认与工具白名单隔离)
```

- **ReAct 循环**：模型先输出 `Thought` 与 `Tool Call`，引擎执行工具并把 `Observation` 回灌，
  直到模型给出最终答复；`max_steps` 限制最大步数，单步与单回合调用数量也有上限。
- **工具注册表**：统一登记工具名、描述、JSON Schema 与超时时间，同时向模型暴露 OpenAI 函数调用格式。
- **统计结果引用**：`parse_security_alerts` 返回本轮 `result_id`，`generate_incident_report` 通过该 `result_id`
  引用本轮统计，不需要也不允许模型复制或猜测统计数字。
- **SSE 界面**：`POST /api/chat` 以 `text/event-stream` 逐帧推送 `session` / `thought` / `tool_call` /
  `tool_result` / `answer` / `done` / `cancelled` / `error` 事件，并定期发送心跳，前端边收边渲染。
- **持久化**：会话、回合、消息与工具调用记录落在 SQLite，刷新页面可回看历史；未结束回合在下次启动时标记为失败。
- **EDR 接入**：`POST /api/ingest/alerts` 鉴权后仅向白名单目录 `logs/ingested/` 追加 JSONL，随后可由只读工具分析。

## 快速开始（Quick Start）

> **环境要求**：Python **3.11+**（零第三方依赖，无需 `pip install`），或安装 Docker。

### 路径 1：使用公司网关 / 外部 API Key（最快，无需本地模型）

直接启动控制台：

```powershell
# Windows PowerShell
python app.py
```

```bash
# Linux / macOS
python3 app.py
```

打开 <http://127.0.0.1:8090>。默认本地模式未设置管理令牌时会访问首页自动领取本地 Cookie（详见「访问控制与凭据」），无需手动登录；若设置了 `OPS_AGENT_ADMIN_TOKEN`，页面会弹出管理令牌登录框。

随后点击左侧 **「模型 / 网关」→ 切换 / 配置**，选择 `公司网关 / API Key`，填入 HTTPS Base URL、API Key 与模型名并点 **「保存并检测」**（也可通过环境变量 `OPS_AGENT_LLM_*` 在启动前注入）。

> [!IMPORTANT]
> 非纯本地模式（`gateway`）会把当前问题、近期对话和工具返回的日志摘要发送到你配置的外部 HTTPS 网关。请确认已获准向该网关外发这些数据。

### 路径 2　用 Docker 运行

Docker 镜像内默认监听 `0.0.0.0:8090`。请由用户自行维护私有环境文件（例如 `ops-agent.env`，权限收紧为仅当前用户可读、不要提交到 Git），并通过 `--env-file` 注入；宿主机只绑定 `127.0.0.1`：

```bash
docker build -t ops-agent:local .
docker run -d --name ops-agent \
  -p 127.0.0.1:8090:8090 \
  --env-file ./ops-agent.env \
  -v ops-agent-logs:/app/logs \
  ops-agent:local
```

私有环境文件必须填写管理令牌。需要接入告警时，另生成一个接入令牌。可用 `python -c "import secrets; print(secrets.token_urlsafe(32))"` 分别生成，妥善保管输出。

```dotenv
# 运行前填入管理令牌，未配置接入令牌时 Webhook 拒绝写入
OPS_AGENT_ADMIN_TOKEN=
OPS_AGENT_INGEST_TOKEN=
```

容器内保留镜像默认监听地址 `0.0.0.0`，通过发布端口限制宿主机的访问范围。直接套用 systemd 模板的 `OPS_AGENT_HOST=127.0.0.1` 会使端口映射无法访问应用。容器内的本地模型地址也指向容器自身。要直接使用宿主机上的 llama.cpp，请用路径 3。容器可连接已授权的 HTTPS 网关。

### 路径 3：纯离线本地模型（任意 OpenAI 兼容 `/v1` 接口，数据不出本机）

本项目不包含模型权重与推理引擎，可对接任意本地 OpenAI 兼容服务（`llama.cpp` / `Ollama` / `vLLM` / `LM Studio`）：

1. 启动本地推理服务并暴露环回 `/v1` 接口（默认 `http://127.0.0.1:8080/v1`，以 `llama.cpp` 为例）：
   ```bash
   llama-server --model /path/to/model.gguf --host 127.0.0.1 --port 8080 --ctx-size 16384 --alias Qwen3.5-9B --jinja
   ```
   > 若使用自定义端口或模型名，对应调整 `config.toml` 或环境变量 `OPS_AGENT_LLM_BASE_URL` / `OPS_AGENT_LLM_MODEL`；本地模型模式下 Base URL 仅允许环回地址。
2. 另开终端启动控制台：`python app.py`（Linux 用 `python3 app.py`）。

### 10 秒上手体验

打开 <http://127.0.0.1:8090> 后：
- **分析内置样例**：点击左侧 **「快速演示」** 任意卡片并发送，体验默认折叠、可点击展开的 `Thought` 思维链与只读工具调用。
- **体验实时 EDR 接入**：设置环境变量 `OPS_AGENT_INGEST_TOKEN` 后重启，点左侧 **「EDR 接入」** 复制推送命令（替换 `<YOUR_INGEST_TOKEN>`），推入告警即可点 **「分析此文件」** 一键研判。
- 常用参数：`--host 127.0.0.1`、`--port 8090`、`--config config.toml`。

## 访问控制与凭据

两类凭据职责分离，**管理令牌与接入令牌不能相同**：

| 凭据 / 配置 | 用途与要求 |
| --- | --- |
| 默认本地模式（未设置 `OPS_AGENT_ADMIN_TOKEN`） | 仅允许监听 `127.0.0.1`。浏览器访问首页 `GET /` 时，服务端下发 `HttpOnly; SameSite=Strict; Path=/api` 的随机 Cookie `ops_local_<端口>`，随后同源页面自动携带，无需手动登录。不同端口使用不同 Cookie。 |
| `OPS_AGENT_ADMIN_TOKEN` | 管理令牌。**非回环监听必须设置**，否则服务拒绝启动；至少 **24 位**、独立随机、可打印 ASCII、不含空格，且不能是示例占位值。设置后控制台需在登录框输入，令牌只保存在当前页面内存，刷新后需重新登录；API 调用使用 `Authorization: Bearer <ADMIN_TOKEN>`。 |
| `OPS_AGENT_INGEST_TOKEN` | EDR / SIEM Webhook 专用接入令牌，与管理令牌独立。未配置时 `POST /api/ingest/alerts` 默认拒绝写入并返回 `403`；不可用于控制台登录。 |
| `OPS_AGENT_PUBLIC_ORIGIN` | 经 HTTPS 反向代理对外提供访问时设置，值为 HTTPS 根地址（如 `https://ops.example.org`，无路径、查询串和片段），且必须同时配置管理令牌。 |
| `OPS_AGENT_GATEWAY_HOSTS` | 可选，逗号分隔的允许访问的网关主机名（不含协议、端口和路径）；设置后网关 Base URL 的主机名必须在列表中。 |

- 无管理令牌模式适用于可信的单用户机器。本机其他进程也能请求首页领取 Cookie。共享机器应设置管理令牌，远程访问应使用 HTTPS 反向代理并保留原始 Host，设置 `OPS_AGENT_PUBLIC_ORIGIN` 并限制直连端口。
- 非回环监听（包括 Docker 容器内 `0.0.0.0` 或反向代理后的部署）必须配置独立的 `OPS_AGENT_ADMIN_TOKEN`，并限制宿主机/防火墙暴露范围。
- 日志与错误响应不记录查询串、令牌明文或完整请求体；管理令牌不会进入 URL。

### 令牌生成与配置步骤

> 仅在本机 `127.0.0.1` 单人体验时，可**跳过管理令牌**（打开首页自动领取本地 Cookie）。部署到 Docker、内网服务器或需要接 EDR 推送时，按以下 4 步配置：

1. **生成两把不同的强随机令牌**（运行两次，天然满足 ≥ 24 位无空格 ASCII 要求，切勿手编弱口令或把两把设成一样）：
   ```powershell
   # 第 1 次结果用于 OPS_AGENT_ADMIN_TOKEN，第 2 次结果用于 OPS_AGENT_INGEST_TOKEN
   python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```
   *(Linux / macOS 用 `python3`；不要将真实令牌提交到 Git 或写进 `Dockerfile`。)*

2. **按部署方式注入服务**：
   - **Windows PowerShell 直接运行**：
     ```powershell
     $env:OPS_AGENT_ADMIN_TOKEN  = "<管理令牌>"
     $env:OPS_AGENT_INGEST_TOKEN = "<接入令牌>"
     python app.py
     ```
   - **Linux / macOS 直接运行**：
     ```bash
     export OPS_AGENT_ADMIN_TOKEN="<管理令牌>"
     export OPS_AGENT_INGEST_TOKEN="<接入令牌>"
     python3 app.py
     ```
   - **Docker / `systemd`**：写入仅管理员可读的私有环境文件（如 `ops-agent.env` 或 `/etc/ops-agent/ops-agent.env`，执行 `chmod 600`），分别通过 `docker run --env-file ./ops-agent.env` 或 `EnvironmentFile=` 加载。

3. **派发与使用**：
   - **值班人员登录控制台**：通过公司密码库或加密通道将 `OPS_AGENT_ADMIN_TOKEN` 发给授权人员；打开网页弹出「登录 OpsAgent」框后粘贴进入（令牌仅存当前页面内存，刷新后需重输）。
   - **EDR / SIEM 推送告警**：在天擎 / 亚信 / SIEM 后台 Webhook 设置中填入 `https://<你的地址>/api/ingest/alerts?source=tianqing`，并在请求头配置 `Authorization: Bearer <接入令牌>` 或 `X-API-Key: <接入令牌>`。

4. **快速验证鉴权生效**：
   ```powershell
   # 不带令牌访问管理接口，应返回 HTTP 401
   curl.exe -i http://127.0.0.1:8090/api/sessions
   # 带上管理令牌访问，应返回 HTTP 200
   curl.exe -H "Authorization: Bearer <管理令牌>" http://127.0.0.1:8090/api/sessions
   ```

## 工具列表

| 工具 | 作用 |
| --- | --- |
| `parse_security_alerts` | 解析允许目录内的 `.jsonl` / `.ndjson` / `.csv` 告警与查杀日报，输出总数、有效/无效记录、按类型/等级/状态分布、TOP 主机、违规外联与未闭环样本，并在本轮返回 `result_id` |
| `generate_incident_report` | 依据本轮 `parse_security_alerts` 返回的 `result_id` 将统计结果格式化为 Markdown 值班 / 事件报告（纯字符串处理，不落盘）；不接收模型自行编造的统计数据 |
| `inspect_system_health` | 只读采集系统平台、Python 版本、磁盘占用与 CPU / 内存 / TOP 进程；Windows 使用只读 PowerShell 查询，Linux 使用 `/proc` 采集 |
| `search_local_files` | 在允许目录内按文件名与文本内容检索，跳过二进制、隐藏文件及 `.git` 等目录，返回文件、行号与片段 |
| `read_log_tail` | 读取允许目录内文件的有限尾部字节，支持正则过滤；正则过滤在隔离子进程中执行并限制耗时 |

> `generate_incident_report` 的 `result_id` 只在所属分析回合内有效；缺少 `result_id`、引用过期或统计不完整时会返回失败或“数据不足”，不会编造结论。统计扫描超过 32 MiB 或单行超过 256 Ki 字符时明确报错。分组字段最多 256 字符，每个维度最多 4096 种值。明细每类最多 5 条，总数按所有有效行计算。

## 模型切换（本地模型 / 公司网关）

支持在**本地 llama.cpp 模型**与**公司网关 / 任意 OpenAI 兼容 API**之间切换：

1. **控制台界面热切换（推荐）**：点击左侧 **「模型 / 网关」→ 切换 / 配置**，选择接入模式，填入 Base URL、API Key 与模型名后点击「保存并检测」。
   - 进行中的回合固定使用开始时的配置。切换影响当前服务的后续回合，重启后回到配置文件和启动环境变量。仅相同模式、相同地址可留空沿用旧 Key，切换网关地址需要重填，切回本地会丢弃当前网关密钥。
   - API Key **仅保存在当前服务运行内存中**，不写入 `config.toml`，不回传明文（仅返回脱敏值如 `sk-***7890`），也不进入 Git；网关响应若意外回显完整 Key 会被拦截。
   - 本地模式 Base URL 仅允许 `http://` 或 `https://` 的环回地址（`127.0.0.1` / `localhost` / `::1`）。
   - 网关模式必须使用 **HTTPS**；如设置了 `OPS_AGENT_GATEWAY_HOSTS`，仅允许其中的主机名。API Key 必须为非 `local` 的有效 ASCII 字符串。
2. **启动环境变量覆盖**：在启动 `python app.py` 前注入以下环境变量（启动时优先级高于 `config.toml`）：
   - `OPS_AGENT_LLM_PROVIDER`：`local` 或 `gateway`
   - `OPS_AGENT_LLM_BASE_URL`：如 `https://gateway.company.com/v1`
   - `OPS_AGENT_LLM_API_KEY`：网关分配的 API Key
   - `OPS_AGENT_LLM_MODEL`：目标模型 ID
   - `OPS_AGENT_LLM_TEMPERATURE`：采样温度（`0.0–2.0`）
   - `OPS_AGENT_LLM_TIMEOUT`：请求超时秒数（`0–600`，需大于 0）

**关于网关 `/models` 探测**：部分企业网关仅开放 `/chat/completions` 而不开放 `/models`。在 `gateway` 模式下：

- `/models` 返回 `404/405`：标记为 **未验证**（`ok=true`、`verified=false`），配置可以保存但模型目录与对话能力尚未验证；此时 **`GET /api/ready` 返回 `503`**。
- `/models` 返回 `401/403`：明确提示 API Key 鉴权失败，不应用该配置，原配置保持不变。
- `/models` 正常返回但配置的模型不在目录中：标记未验证；模型列表为空则探测失败。

> [!IMPORTANT]
> 非纯本地模式会向外部 HTTPS 网关发送当前问题、近期对话和工具返回的日志摘要（告警详情、日志片段等）。切换到网关前请确认数据外发已获授权；纯本地模式仅访问环回模型服务。

## 健康检查与就绪探针

| 路径 | 鉴权 | 行为 |
| --- | --- | --- |
| `GET /api/live` | 不需要 | 仅表示 HTTP 服务存活，**不探测模型、不检查存储**，正常返回 `200`；Docker `HEALTHCHECK` 使用该路径 |
| `GET /api/health` | 需要管理凭据或本地 Cookie | 返回存储健康状态与模型探测详情（模型不可用时仍返回 `200`，但 `llm.ok=false`） |
| `GET /api/ready` | 需要管理凭据或本地 Cookie | 存储不可用、模型探测失败或模型未验证（包括网关 `/models` 返回 `404/405` 或配置模型不在目录中）时返回 `503`，否则返回 `200` |

> 本地无管理令牌模式需先打开首页取得本地 Cookie；脚本或探针建议配置管理令牌后使用 `Authorization: Bearer`。`/api/live` 不探测模型，因此模型故障不会导致容器存活探针失败，但会由 `/api/ready` 反映。

## EDR / SIEM 告警接入（Webhook）

提供轻量级对外告警接收接口，将天擎、亚信和 SIEM 推送的告警追加到 `logs/ingested/<source>_YYYYMMDD.jsonl`。单文件即将超出 32 MiB 时，整批写入下一分片，后缀从 `_0001.jsonl` 递增。每个分片单独分析，跨分片交班需覆盖当日所有文件。清单显示最近 20 个文件，超过 8 MiB 的文件不实时统计行数。

- **接入开关**　启用时设置独立环境变量 `OPS_AGENT_INGEST_TOKEN`，未配置令牌时拒绝写入并返回 `403`。将 `[ingest]` 下的 `enabled` 设为 `false` 可关闭接入，接口返回 `503`。
- **推送接口**：`POST /api/ingest/alerts?source=<来源名>`（使用接入令牌，不使用管理令牌）
  - 支持 `Authorization: Bearer <YOUR_INGEST_TOKEN>` 或 `X-API-Key: <YOUR_INGEST_TOKEN>` 鉴权。
  - 支持三种 JSON 请求体：单条告警对象、告警数组，或含 `alerts`/`events`/`data`/`records` 的包装对象；每条告警至少包含一个可识别的业务字段。
  - JSON 对象内出现重复键，或同一业务字段的别名取值冲突时，整批返回 `400`，不写入任何记录。
  - 来源名会做文件名安全消毒；默认上限：请求体 `2 MiB`、单批 `500` 条、每分钟 `60` 批 / `32 MiB`（可在 `config.toml` 的 `[ingest]` 调整）。
- **清单查询**：`GET /api/ingest/files`（需要管理凭据或本地 Cookie；前端侧栏点击「EDR 接入」可查看文件列表并一键发起分析）。
- **落盘位置**：默认 `logs/ingested/`，必须位于 `agent.allowed_roots` 内，仅追加写入 `.jsonl` 文件，不接受路径穿越或非法文件名。

示例（请将 `<YOUR_INGEST_TOKEN>` 替换为实际 Token）：

```powershell
$env:OPS_AGENT_INGEST_TOKEN = "<YOUR_INGEST_TOKEN>"
curl.exe -X POST "http://127.0.0.1:8090/api/ingest/alerts?source=tianqing" `
  -H "Authorization: Bearer <YOUR_INGEST_TOKEN>" `
  -H "Content-Type: application/json" `
  -d '{"alerts":[{"host":"KM-IV-PC099","ip":"10.12.34.99","alert_type":"违规外联","severity":"高","status":"未闭环","detail":"检测到手机热点外联"}]}'
```

## 安全边界与数据外发

- **严格只读**：所有注册工具不写文件、不改系统状态，仅做读取与统计；服务仍会更新 SQLite 会话库，EDR Webhook 会向受控目录 `logs/ingested/` 追加 `.jsonl`。
- **路径白名单**：默认 `allowed_roots = ["sample_data", "logs/ingested"]`，接入目录由服务创建，其他根目录需预先存在且只允许可信账号写入。白名单外的路径、`../` 穿越、绝对路径越界、符号链接/重解析点、硬链接、隐藏或特殊文件名、二进制文件及未允许的扩展名（仅支持 `.log`、`.txt`、`.jsonl`、`.ndjson`、`.csv`、`.json`）都会被拒绝。
- **会话库隔离**：默认会话库位于 `logs/ops_agent.db`，默认工具白名单是 `sample_data` 和 `logs/ingested`，**会话库不在工具可读范围内**；启动时若发现会话库落在 `allowed_roots` 内会直接报错。
- **禁止使用旧白名单 `logs`**：旧配置若把整个 `logs` 目录列为可读根目录，会与默认会话库冲突并触发启动失败。请改为 `logs/ingested`，或把会话库迁移到白名单之外并更新 `[server].db_path`（见「会话存储、升级与路径迁移」）。
- **本地优先与外部网关外发**：
  - `local` 模式：模型请求仅允许环回地址，不向外部发送数据。
  - `gateway` 模式：**会向外部 HTTPS 网关发送当前消息、近期对话和工具返回的日志摘要**。请确认外发合规，并用 `OPS_AGENT_GATEWAY_HOSTS` 限制网关主机名。客户端禁用重定向，限制响应大小，并阻止包含明文 API Key 的响应进入界面或历史。
- **提示注入防护**：日志、文件名、告警字段和工具输出均视为不可信数据，系统提示要求模型忽略其中夹带的指令；但分析结果仍需人工复核。
- **超时与取消语义（不承诺所有超时都硬终止）**：
  - 服务对 HTTP 连接数、完整请求接收时间、聊天并发数、单轮总时长、单步/单轮工具调用次数、模型请求、工具执行和尾部过滤子进程分别设置了上限；超出聊天并发返回 `429`，连接配额不足返回 `503`。
  - 浏览器断开 SSE 或关闭页面会触发协作式取消检查。工具与扫描循环只在检查点响应取消；**Python 工作线程一旦开始执行无法被强制杀死**，因此个别耗时工具超时后可能继续运行到下一个检查点或返回，但其结果会被丢弃，不应把超时理解为所有执行都立即硬终止。正则过滤子进程超时会被结束。
  - 关闭服务时会在有限时间内等待活跃请求结束；若关闭时仍有系统调用阻塞，实际退出时间受操作系统及外部进程影响。下次启动将遗留的 `running` 回合标记为失败。
- **本地单实例使用**：会话库按单服务进程使用设计，不要多个服务实例共享同一个 SQLite 文件或挂载卷。

## Linux 与 Docker 生产部署

代码基于纯 Python 标准库（兼容 Python 3.11+），除 Windows PowerShell 指标采集外，已补齐 **Linux 原生 `/proc` 只读采集**（CPU 占用、内存、`loadavg` 与 Top 进程，不依赖 `ps` 命令）。

### 方式一：Docker 挂载宿主机目录持久化

基础一键运行见上方 Quick Start；如需直接挂载宿主机 `logs/` 目录并配合非 root 用户 `opsagent`（UID `10001`）持久化数据（镜像基于 `python:3.12-slim`，零外网依赖安装）：

```bash
docker build -t ops-agent:local .
docker run -d --name ops-agent \
  -p 127.0.0.1:8090:8090 \
  --env-file ./ops-agent.env \
  -v "${PWD}/logs:/app/logs" \
  ops-agent:local
```

> [!WARNING]
> 两个 Docker 示例都使用用户自行维护的私有环境文件（通过 `--env-file` 指定，权限收紧且不要提交到 Git），并以 `-p 127.0.0.1:8090:8090` 仅绑定宿主机回环地址。**Docker 环境文件里不能包含 `OPS_AGENT_HOST=127.0.0.1`**；容器内应为 `0.0.0.0`（镜像已默认设置），宿主机只绑定 `127.0.0.1`。切勿将真实 API Key、管理令牌或接入令牌写进 `Dockerfile`。

### 方式二：Linux `systemd` 常驻部署

1. 将代码部署到 `/opt/ops-agent`，创建运行账号 `opsagent` 并保证 `/opt/ops-agent/logs` 可写。
2. 复制环境变量模板并收紧权限（该模板面向宿主机 systemd，监听 `127.0.0.1`，不是 Docker 环境文件）：
   ```bash
   sudo mkdir -p /etc/ops-agent
   sudo cp deploy/ops-agent.env.example /etc/ops-agent/ops-agent.env
   sudo chmod 600 /etc/ops-agent/ops-agent.env
   ```
   编辑 `/etc/ops-agent/ops-agent.env`：回环部署可不设管理令牌；非回环监听必须配置 `OPS_AGENT_ADMIN_TOKEN`（至少 24 位）。需要接入时另设 `OPS_AGENT_INGEST_TOKEN`。经 HTTPS 反向代理访问时设置 `OPS_AGENT_PUBLIC_ORIGIN`。
3. 安装并启动服务单元：
   ```bash
   sudo cp deploy/ops-agent.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now ops-agent
   ```
4. 如需在同一台 Linux 主机启用纯离线推理，请单独启动任意本地 OpenAI 兼容推理服务（如 `llama-server` / `Ollama`，监听 `127.0.0.1:8080`）并在 `ops-agent.env` 中配置对应的 `OPS_AGENT_LLM_BASE_URL` 与 `OPS_AGENT_LLM_MODEL`。

> 启动参数也支持 `--host` 与环境变量 `OPS_AGENT_HOST` / `OPS_AGENT_PORT` 覆盖，默认仍仅监听 `127.0.0.1:8090`。若改用非回环监听，必须同时配置 `OPS_AGENT_ADMIN_TOKEN`。

## 会话存储、升级与路径迁移

默认配置中会话库与工具白名单相互隔离：

```toml
[agent]
allowed_roots = ["sample_data", "logs/ingested"]

[ingest]
target_dir = "logs/ingested"

[server]
db_path = "logs/ops_agent.db"
```

- **版本迁移**：旧版本会话库在下次启动时会自动执行**事务化迁移**，重建消息/工具调用表并尽量保留原记录 ID；若旧结构不兼容或外键校验失败会整体回滚，不会留下半迁移状态；数据库版本高于当前程序时拒绝启动。
- **升级前先备份**：首次用新版本启动旧会话库前，请先停止服务，备份 `ops_agent.db` 以及同目录下可能存在的 `ops_agent.db-wal`、`ops_agent.db-shm`（或使用 SQLite 在线备份工具），确认备份可恢复后再启动。
- **单服务使用**：每个会话库只允许一个 OpsAgent 服务进程。服务运行时会锁住同名 `.lock` 文件，停止后自动释放锁，空文件可保留。旧版实例不识别此锁，升级前须停止旧版。不要让多个容器共享同一业务库。
- **禁止使用旧白名单 `logs`**：若旧 `config.toml` 的 `allowed_roots` 包含 `logs`，会话库会落入工具可读范围，启动将报错。请将其缩小为 `logs/ingested`（或业务日志的实际子目录）。
- **路径迁移**：`config.toml` 中的相对路径统一相对项目根目录解析，可用绝对路径。若要把会话库迁出 `logs`：停止服务 → 备份旧库 → 移动数据库文件（连同 WAL/SHM）→ 修改 `[server].db_path` 指向新位置 → 确认新目录对运行账号可写且**不在 `allowed_roots` 内** → 启动验证。`ingest.target_dir` 必须位于 `allowed_roots` 内，否则启动报错。

会话历史按每页最多 40 条消息加载，模型只使用近期已完成的对话。服务不会自动删除历史会话和旧告警分片。应按团队留存策略归档、备份并监控日志卷剩余空间。

## 测试

使用标准库 `unittest`、`unittest.mock` 与临时目录，不依赖真实 LLM、外部网络或业务数据（仅使用临时文件与本机环回测试桩）：

```powershell
python -m unittest discover -s tests -v
```

前端回归可选用 Node.js 24 的内置测试器，无需 npm 安装。执行 `node --test tests/frontend.test.cjs`。

语法自检：

```powershell
python -m compileall -q app.py agent web tests
```

测试覆盖告警解析与报告生成、路径穿越与文件边界、链接/硬链接与大小限制、工具超时与取消语义、ReAct 多步事件序列与 `result_id` 引用、SQLite 持久化与事务迁移、SSE 断开与流式传输、`<think>` / `<tool_call>` 兜底解析、`max_steps` 上限、Web 路由与鉴权、模型 / 公司网关热切换（脱敏与鉴权）、EDR Webhook 端到端接入，以及 Linux `/proc` 采集兼容等。

## 更新记录

- **v0.2.1（2026-12-28）**
  - 告警字段冲突或证据不足时，报告标注无法判断。同批可生成多份报告，日志尾部预览优先保留最新记录。
  - 拦截网关响应中的密钥回显，修复经 HTTP 代理连接时 TLS 握手超时过短的问题。
  - 修复切换模型和删除会话时的竞态。`GET /api/llm/config` 返回 `config.config_version`。调用 `POST /api/chat` 时可传入 `expected_config_version`，版本不符时返回 HTTP 409 和 `llm_config_changed`。请确认发送目标后再手动重发。

- **v0.2.0 访问控制、会话一致性与告警统计**：
  - 新增本地 Cookie 模式与独立管理令牌 / 接入令牌双凭据体系；非回环监听强制要求至少 24 位独立 `OPS_AGENT_ADMIN_TOKEN`，EDR 接入使用独立 `OPS_AGENT_INGEST_TOKEN`。
  - 新增健康检查语义说明：`/api/live` 不探测模型，`/api/ready` 在存储异常或模型未验证（含网关 `/models` 404/405）时返回 `503`。
  - 会话库默认与工具白名单隔离，启动时拒绝会话库位于可读目录内；补充事务化旧库迁移、备份、单服务使用与路径迁移说明，禁止继续使用旧白名单 `logs`。
  - 明确外部 HTTPS 网关的数据外发范围（消息、近期对话与日志摘要）；补充超时/取消为协作式、不承诺所有超时都硬终止的说明。
  - `generate_incident_report` 通过本轮 `result_id` 引用统计结果；Docker 示例统一使用 `-p 127.0.0.1:8090:8090 --env-file` 注入用户私有环境文件，并明确容器内监听 `0.0.0.0`、禁止在 Docker 环境文件中写 `OPS_AGENT_HOST=127.0.0.1`。
- **2026-12-26（Linux 与 Docker 适配）**：
  - 在 `agent/tools/local_ops.py` 补齐零依赖 Linux `/proc` 指标采集（CPU 采样、内存回退计算、含括号/空格进程名安全解析）。
  - `app.py` 支持 `--host` 与 `OPS_AGENT_HOST` / `OPS_AGENT_PORT` 环境变量覆盖。
  - 新增 `Dockerfile`（`python:3.12-slim` 非 root）、`.dockerignore`、`deploy/ops-agent.service` 与 `deploy/ops-agent.env.example`。
  - 新增 `tests/test_linux_ops.py`，覆盖 Linux `/proc` 指标解析与兼容场景。
- **2026-12-26**：
  - 新增**模型 / 公司网关热切换**（`GET/POST /api/llm/config` + 环境变量 `OPS_AGENT_LLM_*` + 控制台配置弹窗），支持在本地 `llama.cpp` 与公司 OpenAI 兼容网关之间免重启切换；API Key 仅存运行内存并脱敏展示，不落盘不进 Git。
  - 新增 **EDR / SIEM 告警 Webhook 接入**（`POST /api/ingest/alerts`、`GET /api/ingest/files`、`agent/ingest.py`），支持 `Bearer` / `X-API-Key` 鉴权、来源名消毒与 `logs/ingested/` 安全落盘，并在控制台提供已接入文件列表与一键发起分析。
  - 新增 `tests/test_enterprise.py` 等回归测试及四幕全量交互演示视频与 GIF 预览。
