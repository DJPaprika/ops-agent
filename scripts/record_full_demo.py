"""OpsAgent 四幕全量真实交互演示录制总控脚本（纯 Python 3.14 标准库）。

覆盖完整闭环：
1. 真实子进程启动 `python app.py`（展示打码后的 PowerShell 启动终端）
2. 本地模型模式分析内置 `sample_data/endpoint_alerts.jsonl`（通过临时本地 OpenAI 模拟桩，零改动业务代码）
3. 在控制台界面热切换至真实外部网关 API Key（密码框打码 + 画面自动脱敏）
4. 通过 `POST /api/ingest/alerts` 真实推入 3 条天擎风格 EDR 告警，并由真实外部大模型在线驱动
   ReAct 工具调用完成研判与日报输出。

安全红线：
- 本脚本绝不硬编码或落盘任何真实 API Key / Token；
- 运行前请通过环境变量传入 `DEMO_GATEWAY_API_KEY`（可选覆盖 `DEMO_GATEWAY_URL`、`DEMO_GATEWAY_MODEL`）；
- 所有临时文件、临时数据库与演示用 `logs/ingested/tianqing_demo_*.jsonl` 均在结束时自动清理。
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEMO_DIR = PROJECT_ROOT / "docs" / "demo"
TMP_DIR = PROJECT_ROOT / "tmp"
FRAMES_DIR = TMP_DIR / "demo_full_frames"
DEMO_DB = TMP_DIR / "demo_full.db"
DEMO_CONFIG = TMP_DIR / "demo_full_config.toml"
STARTUP_LOG = TMP_DIR / "demo_startup.log"
INGEST_DIR = PROJECT_ROOT / "logs" / "ingested"

MP4_PATH = DEMO_DIR / "ops-agent-full-demo.mp4"
GIF_PATH = DEMO_DIR / "ops-agent-full-demo.gif"
PREVIEW_PATH = DEMO_DIR / "ops-agent-full-preview.png"
CDP_SCRIPT = PROJECT_ROOT / "scripts" / "cdp_full_capture.mjs"

MAX_GIF_BYTES = 8 * 1024 * 1024

STEP1_REASONING = (
    "用户要求我分析一个安全告警文件，并生成一份白班值班日报。我需要：\n\n"
    "1. 首先使用 parse_security_alerts 工具解析 sample_data/endpoint_alerts.jsonl 文件\n"
    "2. 然后使用 generate_incident_report 工具生成白班值班日报\n\n"
    "让我先调用 parse_security_alerts 工具来获取告警统计数据。"
)

STEP2_REASONING = (
    "我已经获取了告警统计数据，接下来调用 generate_incident_report 工具生成 Markdown 格式的白班值班日报。"
)

STEP3_REASONING = (
    "已成功解析告警文件并生成白班值班日报，现在向用户呈现清晰的分析结论与处置建议。"
)

FINAL_SAMPLE_ANSWER = """已完成对 `sample_data/endpoint_alerts.jsonl` 的终端安全告警分析，并生成白班值班日报。

## 📊 告警概览

- **告警总数**：12 条
- **按级别**：中 5，高 4，低 3
- **按状态**：已闭环 5，处理中 4，未闭环 3
- **按类型**：病毒木马查杀 4，违规外联 3，双网卡告警 3，绕过准入认证 2
- **重点主机**：KM-IV-PC012(2)，KM-V-SRV004(2)，KM-IV-PC031(1)，KM-IV-PC018(1)，KM-V-SRV002(1)

## ⚠️ 违规外联清单（3 条）

| 时间 | 主机 | IP | 级别 | 状态 | 详情 |
|------|------|-----|------|------|------|
| 2026-03-02 08:41:12 | KM-IV-PC012 | 10.12.34.12 | 高 | 未闭环 | 终端检测到通过手机热点访问互联网，目标地址 203.0.113.24:443，已触发外联阻断策略但未确认责任人 |
| 2026-03-02 09:15:37 | KM-IV-PC031 | 10.12.34.31 | 高 | 处理中 | 终端同时连接内网与 4G 上网卡，检测到 DNS 请求发往 114.114.114.114，已通知使用人现场确认 |
| 2026-03-02 17:26:41 | KM-IV-PC022 | 10.12.34.22 | 中 | 处理中 | 终端安装第三方代理软件绕过网关审计，已卸载代理并核查访问记录 |

## 💡 处置建议

1. **违规外联类**：优先断网隔离，保留现场证据后再恢复，确认责任人。
2. **未闭环告警**：逐条确认责任人，当班内完成初步定位。
3. **交班前**：复核所有处理中告警进展，未完成须在交班说明中标注。"""


def pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class LocalLLMStubHandler(BaseHTTPRequestHandler):
    """临时本地 OpenAI 兼容模拟桩：仅用于 Step 2 切换前的本地模型演示。"""

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/").endswith("/models"):
            self._send_json({"object": "list", "data": [{"id": "Qwen3.5-9B-Q4_K_M.gguf"}]})
            return
        self._send_json({"error": "not found"}, status=404)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
        messages = body.get("messages") or []
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        stage = len(tool_msgs)

        if stage == 0:
            time.sleep(0.85)
            msg = {
                "role": "assistant",
                "content": "",
                "reasoning_content": STEP1_REASONING,
                "tool_calls": [
                    {
                        "id": "call_local_1",
                        "type": "function",
                        "function": {
                            "name": "parse_security_alerts",
                            "arguments": json.dumps(
                                {"file_path": "sample_data/endpoint_alerts.jsonl"},
                                ensure_ascii=False,
                            ),
                        },
                    }
                ],
            }
        elif stage == 1:
            time.sleep(0.95)
            last_raw = tool_msgs[-1].get("content") or "{}"
            try:
                parsed = json.loads(last_raw)
            except (TypeError, ValueError):
                parsed = {}
            summary = parsed.get("result") if isinstance(parsed, dict) else {}
            if not isinstance(summary, dict):
                summary = {}
            msg = {
                "role": "assistant",
                "content": "",
                "reasoning_content": STEP2_REASONING,
                "tool_calls": [
                    {
                        "id": "call_local_2",
                        "type": "function",
                        "function": {
                            "name": "generate_incident_report",
                            "arguments": json.dumps(
                                {"title": "白班值班安全告警日报", "summary_data": summary},
                                ensure_ascii=False,
                            ),
                        },
                    }
                ],
            }
        else:
            time.sleep(1.0)
            msg = {
                "role": "assistant",
                "content": FINAL_SAMPLE_ANSWER,
                "reasoning_content": STEP3_REASONING,
            }

        self._send_json(
            {
                "id": "chatcmpl-local-demo",
                "object": "chat.completion",
                "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
            }
        )


def remove_sqlite_files(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        target = Path(f"{db_path}{suffix}")
        if target.exists():
            try:
                target.unlink()
            except OSError:
                pass


def wait_for_health(url: str, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2.0) as resp:
                if resp.status == 200:
                    return
        except Exception:
            pass
        time.sleep(0.2)
    raise RuntimeError(f"等待 OpsAgent 健康检查超时：{url}")


def run_cmd(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    print(f"[执行] {' '.join(cmd)}")
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
    )
    if proc.returncode != 0:
        if proc.stdout:
            print(proc.stdout)
        if proc.stderr:
            print(proc.stderr, file=sys.stderr)
        raise RuntimeError(f"命令失败（退出码 {proc.returncode}）：{cmd[0]}")
    return proc


def encode_outputs(concat_path: Path) -> None:
    DEMO_DIR.mkdir(parents=True, exist_ok=True)
    run_cmd(
        [
            "ffmpeg", "-y", "-f", "concat", "-safe", "0",
            "-i", str(concat_path),
            "-vf", "scale=1280:800:flags=lanczos",
            "-r", "15",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "20",
            "-movflags", "+faststart",
            str(MP4_PATH),
        ]
    )
    run_cmd(
        [
            "ffmpeg", "-y", "-f", "concat", "-safe", "0",
            "-i", str(concat_path),
            "-vf",
            "fps=8,scale=880:-1:flags=lanczos,split[s0][s1];"
            "[s0]palettegen=max_colors=112:stats_mode=diff[p];"
            "[s1][p]paletteuse=dither=bayer:bayer_scale=3",
            str(GIF_PATH),
        ]
    )
    if GIF_PATH.stat().st_size > MAX_GIF_BYTES:
        print(f"[提示] GIF 体积 {GIF_PATH.stat().st_size / 1024 / 1024:.2f} MB 超过 8 MB，二次压缩…")
        run_cmd(
            [
                "ffmpeg", "-y", "-f", "concat", "-safe", "0",
                "-i", str(concat_path),
                "-vf",
                "fps=6,scale=760:-1:flags=lanczos,split[s0][s1];"
                "[s0]palettegen=max_colors=96:stats_mode=diff[p];"
                "[s1][p]paletteuse=dither=bayer:bayer_scale=3",
                str(GIF_PATH),
            ]
        )


def main() -> int:
    os.chdir(PROJECT_ROOT)
    gateway_key = os.environ.get("DEMO_GATEWAY_API_KEY", "").strip()
    if not gateway_key:
        print("[错误] 请先设置环境变量 DEMO_GATEWAY_API_KEY（严禁在脚本中硬编码真实密钥）", file=sys.stderr)
        return 1

    gateway_url = os.environ.get("DEMO_GATEWAY_URL", "https://api.deepseek.com/v1").strip()
    gateway_model = os.environ.get("DEMO_GATEWAY_MODEL", "deepseek-flash").strip()
    ingest_token = secrets.token_hex(12)

    TMP_DIR.mkdir(parents=True, exist_ok=True)
    DEMO_DIR.mkdir(parents=True, exist_ok=True)
    if FRAMES_DIR.exists():
        shutil.rmtree(FRAMES_DIR, ignore_errors=True)
    FRAMES_DIR.mkdir(parents=True, exist_ok=True)
    remove_sqlite_files(DEMO_DB)

    # 1. 启动临时本地 LLM 模拟桩线程（仅服务 Step 2 本地模型回放）
    stub_server = ThreadingHTTPServer(("127.0.0.1", 0), LocalLLMStubHandler)
    stub_port = stub_server.server_address[1]
    stub_thread = threading.Thread(target=stub_server.serve_forever, daemon=True)
    stub_thread.start()

    # 2. 写入临时配置文件（绝不含任何真实密钥）
    app_port = pick_free_port()
    DEMO_CONFIG.write_text(
        f"""[llm]
provider = "local"
base_url = "http://127.0.0.1:{stub_port}/v1"
api_key = "local"
model = "Qwen3.5-9B"
temperature = 0.2
timeout_seconds = 120.0

[agent]
max_steps = 6
max_obs_chars = 4000
allowed_roots = ["sample_data", "logs"]

[ingest]
enabled = true
token = ""
target_dir = "logs/ingested"
max_body_bytes = 2097152
max_batch_size = 500

[server]
host = "127.0.0.1"
port = {app_port}
db_path = "tmp/demo_full.db"
""",
        encoding="utf-8",
    )

    # 3. 以真实子进程启动原版 app.py（捕获真实启动日志用于 Step 1 终端画面）
    app_env = dict(os.environ)
    app_env["OPS_AGENT_INGEST_TOKEN"] = ingest_token
    app_env["PYTHONUNBUFFERED"] = "1"
    app_env["PYTHONIOENCODING"] = "utf-8"

    startup_fp = STARTUP_LOG.open("w", encoding="utf-8")
    app_proc = subprocess.Popen(
        [sys.executable, str(PROJECT_ROOT / "app.py"), "--config", str(DEMO_CONFIG), "--port", str(app_port)],
        cwd=str(PROJECT_ROOT),
        env=app_env,
        stdout=startup_fp,
        stderr=subprocess.STDOUT,
    )

    try:
        app_url = f"http://127.0.0.1:{app_port}/"
        wait_for_health(f"http://127.0.0.1:{app_port}/api/health", timeout=15.0)
        startup_fp.flush()
        print(f"[信息] 真实 app.py 子进程已启动：{app_url}")

        # 4. 通过环境变量透传敏感值给 CDP 录制驱动（不写入命令行参数）
        cdp_env = dict(os.environ)
        cdp_env["DEMO_GATEWAY_API_KEY"] = gateway_key
        cdp_env["DEMO_INGEST_TOKEN"] = ingest_token

        proc = run_cmd(
            [
                "node",
                str(CDP_SCRIPT),
                "--url", app_url,
                "--out-dir", str(FRAMES_DIR),
                "--preview", str(PREVIEW_PATH),
                "--gateway-url", gateway_url,
                "--gateway-model", gateway_model,
                "--ingest-url", f"http://127.0.0.1:{app_port}/api/ingest/alerts",
                "--startup-log-file", str(STARTUP_LOG),
            ],
            cwd=PROJECT_ROOT,
            env=cdp_env,
        )
        print(f"[CDP 完成] {proc.stdout.strip()}")

        concat_path = FRAMES_DIR / "frames.ffconcat"
        if not concat_path.is_file():
            raise FileNotFoundError(f"未生成帧清单：{concat_path}")

        encode_outputs(concat_path)
        print(f"[成品] MP4 : {MP4_PATH} ({MP4_PATH.stat().st_size / 1024:.1f} KB)")
        print(f"[成品] GIF : {GIF_PATH} ({GIF_PATH.stat().st_size / 1024 / 1024:.2f} MB)")
        print(f"[成品] PNG : {PREVIEW_PATH} ({PREVIEW_PATH.stat().st_size / 1024:.1f} KB)")
        return 0
    finally:
        app_proc.terminate()
        try:
            app_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            app_proc.kill()
        startup_fp.close()

        stub_server.shutdown()
        stub_server.server_close()
        stub_thread.join(timeout=3)

        # 清理演示产生的所有临时文件及本次演示写入的 tianqing_demo_*.jsonl
        for path in (DEMO_CONFIG, STARTUP_LOG):
            if path.exists():
                try:
                    path.unlink()
                except OSError:
                    pass
        remove_sqlite_files(DEMO_DB)
        if FRAMES_DIR.exists():
            shutil.rmtree(FRAMES_DIR, ignore_errors=True)
        if INGEST_DIR.is_dir():
            for demo_file in INGEST_DIR.glob("tianqing_demo_*.jsonl"):
                try:
                    demo_file.unlink()
                except OSError:
                    pass
        print("[信息] 已终止子进程并彻底清理临时配置、数据库、帧与演示告警文件")


if __name__ == "__main__":
    raise SystemExit(main())
