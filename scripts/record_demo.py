"""OpsAgent 一键演示录制脚本（纯 Python 3.14 标准库）。

功能：
1. 在本机临时端口启动真实 OpsAgentHTTPServer + 真实只读工具注册表 + 临时 SQLite。
2. 使用 ReplayLLMClient 回放 2026-12-16 实测 Qwen3.5-9B 的 3 步 ReAct 推理轨迹
   （工具本身 100% 真实读取 sample_data/endpoint_alerts.jsonl 并生成 Markdown 日报）。
3. 调用 scripts/cdp_capture.mjs 通过无头 Chrome 录制连续帧并拍摄静态封面 PNG。
4. 调用本机 ffmpeg 生成横屏高清 MP4（1280×800）与调色板优化 GIF（≤ 5 MB）。
5. 清理 tmp/ 下的临时帧与临时 SQLite 数据库，绝不触碰 logs/ops_agent.db。
"""

from __future__ import annotations

import json
import os
import shutil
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
FRAMES_DIR = TMP_DIR / "demo_frames"
DEMO_DB = TMP_DIR / "demo_session.db"

MP4_PATH = DEMO_DIR / "ops-agent-demo.mp4"
GIF_PATH = DEMO_DIR / "ops-agent-demo.gif"
PREVIEW_PATH = DEMO_DIR / "ops-agent-preview.png"
CDP_SCRIPT = PROJECT_ROOT / "scripts" / "cdp_capture.mjs"

MAX_GIF_BYTES = 5 * 1024 * 1024

# 来自 2026-12-16 本机 Qwen3.5-9B 实测记录（ops_agent.db ID 2）的三段思维链与最终日报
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

STEP3_REASONING = (
    "已成功解析告警文件并生成白班值班日报。现在我将向用户展示分析结果和生成的报告。"
)

FINAL_ANSWER_MD = """已完成对 `sample_data/endpoint_alerts.jsonl` 的终端安全告警分析，并生成白班值班日报。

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

## 🔴 未闭环告警（7 条）

1. **KM-IV-PC012** - 违规外联（高）- 手机热点访问互联网，未确认责任人
2. **KM-IV-PC031** - 违规外联（高）- 内网+4G 上网卡，已通知用户
3. **KM-V-SRV002** - 双网卡告警（中）- 连接非授权网段 192.168.99.0/24
4. **KM-IV-PC007** - 绕过准入认证（高）- 修改注册表禁用准入客户端
5. **KM-IV-PC022** - 违规外联（中）- 安装第三方代理软件
6. **KM-V-SRV004** - 绕过准入认证（中）- 网卡 MAC 与准入登记信息不一致
7. **KM-IV-PC058** - 双网卡告警（低）- 扩展坞网卡与外置无线网卡同时在线

## 💡 处置建议

1. **违规外联类**：优先断网隔离，保留现场证据后再恢复，确认责任人
2. **未闭环告警**：逐条确认责任人，当班内完成初步定位
3. **病毒木马类**：确认查杀结果，必要时执行全盘扫描
4. **交班前**：复核所有处理中告警进展，未完成须在交班说明中标注

已生成完整的 Markdown 值班日报，可直接用于交班汇报。"""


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
            last_raw = tool_messages[-1].get("content") or "{}"
            try:
                parsed_obs = json.loads(last_raw)
            except (TypeError, ValueError):
                parsed_obs = {}
            summary_data = parsed_obs.get("result") if isinstance(parsed_obs, dict) else {}
            if not isinstance(summary_data, dict):
                summary_data = {}
            return LLMResponse(
                content="",
                reasoning=STEP2_REASONING,
                tool_calls=[
                    ToolCall(
                        id="call_demo_2",
                        name="generate_incident_report",
                        arguments={
                            "title": "白班值班安全告警日报",
                            "summary_data": summary_data,
                        },
                    )
                ],
            )

        time.sleep(1.45)
        return LLMResponse(
            content=FINAL_ANSWER_MD,
            reasoning=STEP3_REASONING,
            tool_calls=[],
        )


def remove_sqlite_files(db_path: Path) -> None:
    """安全删除 SQLite 主文件及 WAL 伴生文件。"""
    for suffix in ("", "-wal", "-shm"):
        target = Path(f"{db_path}{suffix}")
        if target.exists():
            try:
                target.unlink()
            except OSError:
                pass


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

    # 清理历史残留临时文件
    if FRAMES_DIR.exists():
        shutil.rmtree(FRAMES_DIR, ignore_errors=True)
    FRAMES_DIR.mkdir(parents=True, exist_ok=True)
    remove_sqlite_files(DEMO_DB)

    store = SessionStore(DEMO_DB)
    allowed_roots = [PROJECT_ROOT / "sample_data", PROJECT_ROOT / "logs"]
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
                str(FRAMES_DIR),
                "--preview",
                str(PREVIEW_PATH),
            ],
            cwd=PROJECT_ROOT,
        )
        print(f"[CDP 完成] {proc.stdout.strip()}")

        concat_path = FRAMES_DIR / "frames.ffconcat"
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
        store.close()
        remove_sqlite_files(DEMO_DB)
        if FRAMES_DIR.exists():
            shutil.rmtree(FRAMES_DIR, ignore_errors=True)
        print("[信息] 已关闭临时服务并清理 tmp/ 临时帧与临时数据库")


if __name__ == "__main__":
    raise SystemExit(main())
