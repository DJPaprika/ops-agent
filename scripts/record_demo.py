"""OpsAgent 一键演示录制脚本（纯 Python 3.14 标准库）。

功能：
1. 在本机临时端口启动真实 OpsAgentHTTPServer + 真实只读工具注册表 + 临时 SQLite。
2. 使用 ReplayLLMClient 回放 2026-12-16 实测 Qwen3.5-9B 的 2 步 ReAct 推理轨迹
   （工具本身 100% 真实读取 sample_data/endpoint_alerts.jsonl；第二次工具成功后
   由引擎直接返回真实 Markdown 日报）。
3. 调用 scripts/cdp_capture.mjs 通过无头 Chrome 录制连续帧并拍摄静态封面 PNG。
4. 调用本机 ffmpeg 生成横屏高清 MP4（1280×800）与调色板优化 GIF（≤ 5 MB）。
5. 清理 tmp/ 下的临时帧与临时 SQLite 数据库，绝不触碰 logs/ops_agent.db。
"""

from __future__ import annotations

import json
import os
import tempfile
from contextlib import closing
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agent import AgentEngine, LLMResponse, SessionStore, ToolCall  # noqa: E402
from agent.tools import build_default_registry  # noqa: E402
from web import create_server  # noqa: E402

DEMO_DIR = PROJECT_ROOT / "docs" / "demo"
TMP_DIR = PROJECT_ROOT / "tmp"

MP4_PATH = DEMO_DIR / "ops-agent-demo.mp4"
GIF_PATH = DEMO_DIR / "ops-agent-demo.gif"
PREVIEW_PATH = DEMO_DIR / "ops-agent-preview.png"
CDP_SCRIPT = PROJECT_ROOT / "scripts" / "cdp_capture.mjs"

MAX_GIF_BYTES = 5 * 1024 * 1024

# 来自 2026-12-16 本机 Qwen3.5-9B 实测记录（ops_agent.db ID 2）的两段思维链
STEP1_REASONING = (
    "用户要求我分析一个安全告警文件，并生成一份白班值班日报。我需要：\n\n"
    "1. 首先使用 parse_security_alerts 工具解析 sample_data/endpoint_alerts.jsonl 文件\n"
    "2. 然后使用 generate_incident_report 工具生成白班值班日报\n\n"
    "让我先调用 parse_security_alerts 工具来获取告警统计数据。"
)

STEP2_REASONING = (
    "用户要求分析终端安全告警，重点排查违规外联和未闭环项，并生成一份白班值班日报。"
    "我已经获取了告警数据，现在需要生成一份 Markdown 格式的事件/值班报告。\n\n"
    "根据工具返回的数据，我需要：\n"
    "1. 整理告警统计信息\n"
    "2. 重点突出违规外联清单\n"
    "3. 重点突出未闭环告警清单\n"
    "4. 生成白班值班日报\n\n"
    "让我使用 generate_incident_report 工具来生成报告。"
)

FAILURE_ANSWER = "未能生成值班报告：工具返回结果异常，请检查告警文件后重试。"


class ReplayLLMClient:
    """录制专用 LLM 回放客户端：保持真实 ReAct 工具执行与 SSE 帧推送节奏。"""

    def health_check(self) -> dict[str, Any]:
        return {"ok": True, "models": ["Qwen3.5-9B-Q4_K_M.gguf"]}

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        tool_messages = [m for m in messages if m.get("role") == "tool"]
        stage = len(tool_messages)

        if stage == 0:
            time.sleep(1.15)
            return LLMResponse(
                content="",
                reasoning=STEP1_REASONING,
                tool_calls=[
                    ToolCall(
                        id="call_demo_1",
                        name="parse_security_alerts",
                        arguments={"file_path": "sample_data/endpoint_alerts.jsonl"},
                    )
                ],
            )

        if stage == 1:
            time.sleep(1.35)
            raw_obs = tool_messages[-1].get("content") or "{}"
            try:
                parsed_obs = json.loads(raw_obs)
            except (TypeError, ValueError):
                parsed_obs = None
            result = parsed_obs.get("result") if isinstance(parsed_obs, dict) else None
            result_id = result.get("result_id") if isinstance(result, dict) else None
            if (
                not isinstance(parsed_obs, dict)
                or parsed_obs.get("ok") is not True
                or not isinstance(result_id, str)
                or not result_id.strip()
            ):
                return LLMResponse(content=FAILURE_ANSWER, reasoning="", tool_calls=[])
            return LLMResponse(
                content="",
                reasoning=STEP2_REASONING,
                tool_calls=[
                    ToolCall(
                        id="call_demo_2",
                        name="generate_incident_report",
                        arguments={
                            "title": "白班值班安全告警日报",
                            "result_id": result_id.strip(),
                        },
                    )
                ],
            )

        # 第二次工具成功时引擎会直接返回真实报告；走到这里说明工具结果异常。
        return LLMResponse(content=FAILURE_ANSWER, reasoning="", tool_calls=[])


def run_cmd(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    print(f"[执行] {' '.join(cmd)}")
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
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

    # 1. 高清横屏 MP4（1280×800，H.264 yuv420p）
    run_cmd(
        [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_path),
            "-vf",
            "scale=1280:800:flags=lanczos",
            "-r",
            "15",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "20",
            "-movflags",
            "+faststart",
            str(MP4_PATH),
        ]
    )

    # 2. 双遍调色板优化 GIF（控制 ≤ 5 MB）
    run_cmd(
        [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_path),
            "-vf",
            "fps=10,scale=960:-1:flags=lanczos,split[s0][s1];"
            "[s0]palettegen=max_colors=128:stats_mode=diff[p];"
            "[s1][p]paletteuse=dither=bayer:bayer_scale=3",
            str(GIF_PATH),
        ]
    )

    if GIF_PATH.stat().st_size > MAX_GIF_BYTES:
        print(
            f"[提示] GIF 体积 {GIF_PATH.stat().st_size / 1024 / 1024:.2f} MB 超过 5 MB，自动二次压缩…"
        )
        run_cmd(
            [
                "ffmpeg",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_path),
                "-vf",
                "fps=8,scale=840:-1:flags=lanczos,split[s0][s1];"
                "[s0]palettegen=max_colors=96:stats_mode=diff[p];"
                "[s1][p]paletteuse=dither=bayer:bayer_scale=3",
                str(GIF_PATH),
            ]
        )


def main() -> int:
    os.chdir(PROJECT_ROOT)
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    DEMO_DIR.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=TMP_DIR, prefix="sample-demo-") as work:
        root = Path(work)
        frames = root / "frames"
        frames.mkdir()
        with closing(SessionStore(root / "demo.db")) as store:
            return record(store, frames)


def record(store: SessionStore, frames: Path) -> int:
    allowed_roots = [PROJECT_ROOT / "sample_data"]
    registry = build_default_registry(allowed_roots)
    llm = ReplayLLMClient()
    engine = AgentEngine(
        llm=llm,
        registry=registry,
        store=store,
        max_steps=6,
        max_obs_chars=4000,
    )
    server = create_server(
        "127.0.0.1",
        0,
        engine=engine,
        store=store,
        registry=registry,
        llm=llm,
    )
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    print(f"[信息] 临时演示服务已启动: {url}")

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        proc = run_cmd(
            [
                "node",
                str(CDP_SCRIPT),
                "--url",
                url,
                "--out-dir",
                str(frames),
                "--preview",
                str(PREVIEW_PATH),
            ],
            cwd=PROJECT_ROOT,
        )
        print(f"[CDP 完成] {proc.stdout.strip()}")

        concat_path = frames / "frames.ffconcat"
        if not concat_path.is_file():
            raise FileNotFoundError(f"未生成帧清单：{concat_path}")

        encode_outputs(concat_path)

        print(f"[成品] MP4    : {MP4_PATH} ({MP4_PATH.stat().st_size / 1024:.1f} KB)")
        print(f"[成品] GIF    : {GIF_PATH} ({GIF_PATH.stat().st_size / 1024 / 1024:.2f} MB)")
        print(f"[成品] PNG    : {PREVIEW_PATH} ({PREVIEW_PATH.stat().st_size / 1024:.1f} KB)")
        return 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        server.drain()


if __name__ == "__main__":
    raise SystemExit(main())
