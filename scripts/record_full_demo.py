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
- 所有演示告警和临时文件仅在 tmp/ 下的本次录制目录内生成，结束后自动清理。
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import shutil
import ssl
import tempfile
from contextlib import ExitStack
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

EDR_STEP1_REASONING = (
    "用户要求分析新接入的 EDR 告警文件并生成值班日报。"
    "我先调用 parse_security_alerts 读取该文件并获取本轮 result_id。"
)

EDR_STEP2_REASONING = (
    "已完成全量告警统计并拿到 result_id，"
    "接下来直接通过 result_id 引用交给 generate_incident_report 生成可信值班日报，"
    "避免模型重复抄写大段 JSON。"
)


def _find_openssl() -> str:
    found = shutil.which("openssl")
    if found:
        return found
    git_openssl = Path(r"C:\Program Files\Git\usr\bin\openssl.exe")
    if git_openssl.is_file():
        return str(git_openssl)
    raise FileNotFoundError("未找到 openssl 可执行文件，无法生成临时自签 TLS 证书")


def _generate_self_signed_cert(work_dir: Path) -> tuple[Path, Path]:
    """在临时目录生成 1 天有效期的 localhost 自签证书（仅用于本地演示 TLS 校验）。"""
    openssl_bin = _find_openssl()
    cert_path = work_dir / "gateway.crt"
    key_path = work_dir / "gateway.key"
    run_cmd(
        [
            openssl_bin,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-sha256",
            "-days",
            "1",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost,IP:127.0.0.1",
        ]
    )
    return cert_path, key_path


def _extract_jsonl_path(messages: list[dict[str, Any]]) -> str:
    for msg in reversed(messages):
        if msg.get("role") == "user":
            content = str(msg.get("content") or "")
            match = re.search(r"[\w./-]+\.jsonl", content)
            if match:
                return match.group(0)
    return "sample_data/endpoint_alerts.jsonl"


def _make_https_gateway_handler(expected_key: str, model_name: str) -> type[BaseHTTPRequestHandler]:
    """构造绑定独立凭据与模型名的本地 HTTPS 企业网关演示处理器。"""

    class _LocalHTTPSGatewayHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _check_auth(self) -> bool:
            auth = (self.headers.get("Authorization") or "").strip()
            parts = auth.split(None, 1)
            token = parts[1].strip() if len(parts) == 2 and parts[0].lower() == "bearer" else ""
            if not token or not hmac.compare_digest(token, expected_key):
                self._send_json({"error": {"message": "invalid api key"}}, status=401)
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
            if self.path.rstrip("/").endswith("/models"):
                self._send_json({"object": "list", "data": [{"id": model_name}]})
                return
            self._send_json({"error": "not found"}, status=404)

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
            messages = body.get("messages") or []
            tool_msgs = [m for m in messages if m.get("role") == "tool"]
            stage = len(tool_msgs)
            target_file = _extract_jsonl_path(messages)

            if stage == 0:
                time.sleep(0.9)
                msg = {
                    "role": "assistant",
                    "content": "",
                    "reasoning_content": EDR_STEP1_REASONING,
                    "tool_calls": [
                        {
                            "id": "call_gw_1",
                            "type": "function",
                            "function": {
                                "name": "parse_security_alerts",
                                "arguments": json.dumps(
                                    {"file_path": target_file},
                                    ensure_ascii=False,
                                ),
                            },
                        }
                    ],
                }
            elif stage == 1:
                time.sleep(1.0)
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
                    "reasoning_content": EDR_STEP2_REASONING,
                    "tool_calls": [
                        {
                            "id": "call_gw_2",
                            "type": "function",
                            "function": {
                                "name": "generate_incident_report",
                                "arguments": json.dumps(
                                    {
                                        "title": "EDR 实时接入告警研判日报",
                                        "result_id": summary.get("result_id", ""),
                                    },
                                    ensure_ascii=False,
                                ),
                            },
                        }
                    ],
                }
            else:
                msg = {"role": "assistant", "content": "报告未生成，请检查工具结果。"}

            self._send_json(
                {
                    "id": "chatcmpl-https-gw-demo",
                    "object": "chat.completion",
                    "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
                }
            )

    return _LocalHTTPSGatewayHandler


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
            self._send_json({"object": "list", "data": [{"id": "Qwen3.5-9B"}]})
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
                                {"title": "白班值班安全告警日报", "result_id": summary.get("result_id", "")},
                                ensure_ascii=False,
                            ),
                        },
                    }
                ],
            }
        else:
            msg = {"role": "assistant", "content": "报告未生成，请检查工具结果。"}

        self._send_json(
            {
                "id": "chatcmpl-local-demo",
                "object": "chat.completion",
                "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
            }
        )


def wait_for_health(url: str, timeout: float = 15.0) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with opener.open(url, timeout=2.0) as resp:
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
    use_local_tls_gateway = not gateway_key
    gateway_url = os.environ.get("DEMO_GATEWAY_URL", "https://api.deepseek.com/v1").strip()
    gateway_model = os.environ.get("DEMO_GATEWAY_MODEL", "deepseek-flash").strip()
    ingest_token = secrets.token_hex(12)

    TMP_DIR.mkdir(parents=True, exist_ok=True)
    DEMO_DIR.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        work = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=TMP_DIR, prefix="full-demo-")))
        frames = work / "frames"
        frames.mkdir()
        config = work / "config.toml"
        startup_log = work / "startup.log"
        # 目录尾部沿用 logs/ingested，前端的展示路径和工具解析保持一致。
        relative = work.relative_to(PROJECT_ROOT).as_posix()
        ingest_dir = relative + "/logs/ingested"

        stub_server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), LocalLLMStubHandler))
        stub_port = stub_server.server_address[1]
        stub_thread = threading.Thread(target=stub_server.serve_forever, daemon=True)
        stub_thread.start()
        stack.callback(stub_thread.join, 3)
        stack.callback(stub_server.shutdown)

        ssl_cert_file: Path | None = None
        gateway_hosts_override: str | None = None
        if use_local_tls_gateway:
            gateway_key = f"sk-demo-{secrets.token_hex(12)}"
            gateway_model = os.environ.get("DEMO_GATEWAY_MODEL", "corp-sec-llm").strip() or "corp-sec-llm"
            cert_path, key_path = _generate_self_signed_cert(work)
            ssl_cert_file = cert_path
            gateway_hosts_override = "localhost"

            gw_handler = _make_https_gateway_handler(gateway_key, gateway_model)
            gw_server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), gw_handler))
            tls_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
            gw_server.socket = tls_ctx.wrap_socket(gw_server.socket, server_side=True)
            gw_port = gw_server.server_address[1]
            gw_thread = threading.Thread(target=gw_server.serve_forever, daemon=True)
            gw_thread.start()
            stack.callback(gw_thread.join, 3)
            stack.callback(gw_server.shutdown)
            gateway_url = f"https://localhost:{gw_port}/v1"
            print(f"[信息] 已启用本地自签 TLS 企业网关演示服务：{gateway_url}（模型：{gateway_model}）")

        # 2. 写入临时配置文件（绝不含任何真实密钥）
        app_port = pick_free_port()
        config.write_text(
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
allowed_roots = ["sample_data", "{ingest_dir}"]

[ingest]
enabled = true
token = ""
target_dir = "{ingest_dir}"
max_body_bytes = 2097152
max_batch_size = 500

[server]
host = "127.0.0.1"
port = {app_port}
db_path = "{relative}/demo.db"
""",
            encoding="utf-8",
        )

        # 3. 以真实子进程启动原版 app.py（捕获真实启动日志用于 Step 1 终端画面）
        app_env = {k: v for k, v in os.environ.items() if not k.startswith(("OPS_AGENT_", "DEMO_"))}
        if gateway_hosts_override:
            app_env["OPS_AGENT_GATEWAY_HOSTS"] = gateway_hosts_override
        elif os.getenv("OPS_AGENT_GATEWAY_HOSTS"):
            app_env["OPS_AGENT_GATEWAY_HOSTS"] = os.environ["OPS_AGENT_GATEWAY_HOSTS"]
        if ssl_cert_file is not None:
            app_env["SSL_CERT_FILE"] = str(ssl_cert_file)
        app_env["OPS_AGENT_INGEST_TOKEN"] = ingest_token
        app_env["PYTHONUNBUFFERED"] = "1"
        app_env["PYTHONIOENCODING"] = "utf-8"

        startup_fp = stack.enter_context(startup_log.open("w", encoding="utf-8"))
        app_proc = subprocess.Popen(
            [sys.executable, str(PROJECT_ROOT / "app.py"), "--config", str(config), "--port", str(app_port)],
            cwd=str(PROJECT_ROOT),
            env=app_env,
            stdout=startup_fp,
            stderr=subprocess.STDOUT,
        )

        stack.callback(_stop_app, app_proc)
        app_url = f"http://127.0.0.1:{app_port}/"
        wait_for_health(f"http://127.0.0.1:{app_port}/api/live", timeout=15.0)
        startup_fp.flush()
        print(f"[信息] 真实 app.py 子进程已启动：{app_url}")

        # 4. 通过环境变量透传敏感值给 CDP 录制驱动（不写入命令行参数）
        cdp_env = app_env.copy()
        cdp_env["DEMO_GATEWAY_API_KEY"] = gateway_key
        cdp_env["DEMO_INGEST_TOKEN"] = ingest_token

        proc = run_cmd(
            [
                "node",
                str(CDP_SCRIPT),
                "--url", app_url,
                "--out-dir", str(frames),
                "--preview", str(PREVIEW_PATH),
                "--gateway-url", gateway_url,
                "--gateway-model", gateway_model,
                "--ingest-url", f"http://127.0.0.1:{app_port}/api/ingest/alerts",
                "--startup-log-file", str(startup_log),
            ],
            cwd=PROJECT_ROOT,
            env=cdp_env,
        )
        print(f"[CDP 完成] {proc.stdout.strip()}")

        concat_path = frames / "frames.ffconcat"
        if not concat_path.is_file():
            raise FileNotFoundError(f"未生成帧清单：{concat_path}")

        encode_outputs(concat_path)
        print(f"[成品] MP4 : {MP4_PATH} ({MP4_PATH.stat().st_size / 1024:.1f} KB)")
        print(f"[成品] GIF : {GIF_PATH} ({GIF_PATH.stat().st_size / 1024 / 1024:.2f} MB)")
        print(f"[成品] PNG : {PREVIEW_PATH} ({PREVIEW_PATH.stat().st_size / 1024:.1f} KB)")
        return 0


def _stop_app(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


if __name__ == "__main__":
    raise SystemExit(main())
