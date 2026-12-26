// 基于 Node.js v24 原生 WebSocket/fetch 的 Chrome CDP 连续截屏驱动
// 零第三方依赖，仅使用本机 Chrome 与 Node 内置模块。

import { spawn } from "node:child_process";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";

const DEFAULT_CHROME = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";

function parseArgs(argv) {
  const opts = {
    url: "",
    outDir: "",
    preview: "",
    chrome: DEFAULT_CHROME,
    width: 1440,
    height: 900,
  };
  for (let i = 0; i < argv.length; i += 1) {
    const key = argv[i];
    const val = argv[i + 1];
    if (key === "--url") {
      opts.url = val;
      i += 1;
    } else if (key === "--out-dir") {
      opts.outDir = val;
      i += 1;
    } else if (key === "--preview") {
      opts.preview = val;
      i += 1;
    } else if (key === "--chrome") {
      opts.chrome = val;
      i += 1;
    } else if (key === "--width") {
      opts.width = Number(val);
      i += 1;
    } else if (key === "--height") {
      opts.height = Number(val);
      i += 1;
    }
  }
  if (!opts.url || !opts.outDir) {
    throw new Error("必须指定 --url 和 --out-dir");
  }
  return opts;
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function getFreePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      const port = addr && typeof addr === "object" ? addr.port : 0;
      server.close((err) => {
        if (err) reject(err);
        else resolve(port);
      });
    });
    server.on("error", reject);
  });
}

async function waitForPageTarget(port, timeoutMs = 20000) {
  const deadline = Date.now() + timeoutMs;
  const endpoint = `http://127.0.0.1:${port}/json/list`;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(endpoint);
      if (res.ok) {
        const list = await res.json();
        const target = list.find(
          (item) => item && item.type === "page" && item.webSocketDebuggerUrl
        );
        if (target) return target.webSocketDebuggerUrl;
      }
    } catch {
      // 等待 Chrome 调试端口就绪
    }
    await sleep(150);
  }
  throw new Error(`等待 Chrome CDP 调试目标超时 (${timeoutMs}ms)`);
}

class CDPClient {
  constructor(wsUrl) {
    this.wsUrl = wsUrl;
    this.ws = null;
    this.nextId = 1;
    this.pending = new Map();
  }

  async connect() {
    this.ws = new WebSocket(this.wsUrl);
    await new Promise((resolve, reject) => {
      const onOpen = () => {
        cleanup();
        resolve();
      };
      const onError = (err) => {
        cleanup();
        reject(new Error(`CDP WebSocket 连接失败: ${err.message || err}`));
      };
      const cleanup = () => {
        this.ws.removeEventListener("open", onOpen);
        this.ws.removeEventListener("error", onError);
      };
      this.ws.addEventListener("open", onOpen);
      this.ws.addEventListener("error", onError);
    });

    this.ws.addEventListener("message", (event) => {
      let msg;
      try {
        msg = JSON.parse(String(event.data));
      } catch {
        return;
      }
      if (msg.id && this.pending.has(msg.id)) {
        const entry = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        if (msg.error) {
          entry.reject(new Error(msg.error.message || JSON.stringify(msg.error)));
        } else {
          entry.resolve(msg.result);
        }
      }
    });

    this.ws.addEventListener("close", () => {
      for (const [, entry] of this.pending) {
        entry.reject(new Error("CDP WebSocket 已关闭"));
      }
      this.pending.clear();
    });
  }

  send(method, params = {}) {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
      return Promise.reject(new Error("CDP WebSocket 未打开"));
    }
    const id = this.nextId;
    this.nextId += 1;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }

  async evaluate(expression) {
    const res = await this.send("Runtime.evaluate", {
      expression,
      returnByValue: true,
      awaitPromise: true,
    });
    if (res && res.exceptionDetails) {
      const desc =
        res.exceptionDetails.exception?.description ||
        res.exceptionDetails.text ||
        "Runtime.evaluate 异常";
      throw new Error(desc);
    }
    return res?.result?.value;
  }

  close() {
    if (this.ws) {
      try {
        this.ws.close();
      } catch {
        // 忽略关闭异常
      }
    }
  }
}

// 注入轻量虚拟光标与点击波纹，便于演示视频中看清交互落点
const CURSOR_SCRIPT = `(() => {
  if (document.getElementById("__demo_cursor")) return;
  const style = document.createElement("style");
  style.textContent = \`
    #__demo_cursor {
      position: fixed;
      width: 16px;
      height: 16px;
      border-radius: 50%;
      background: rgba(15, 118, 110, 0.22);
      border: 2px solid #0f766e;
      box-shadow: 0 2px 10px rgba(15, 118, 110, 0.28);
      pointer-events: none;
      z-index: 99999;
      transform: translate(-50%, -50%);
      left: 720px;
      top: 450px;
      opacity: 0;
      transition: left 0.42s cubic-bezier(0.22, 1, 0.36, 1),
                  top 0.42s cubic-bezier(0.22, 1, 0.36, 1),
                  opacity 0.25s ease;
    }
    .__demo_ripple {
      position: fixed;
      width: 14px;
      height: 14px;
      border-radius: 50%;
      border: 2.5px solid #0f766e;
      background: rgba(15, 118, 110, 0.16);
      pointer-events: none;
      z-index: 99998;
      transform: translate(-50%, -50%) scale(1);
      animation: __demo_ripple_anim 0.55s ease-out forwards;
    }
    @keyframes __demo_ripple_anim {
      0% { transform: translate(-50%, -50%) scale(0.7); opacity: 0.95; }
      100% { transform: translate(-50%, -50%) scale(3.4); opacity: 0; }
    }
  \`;
  document.head.appendChild(style);
  const dot = document.createElement("div");
  dot.id = "__demo_cursor";
  document.body.appendChild(dot);

  window.__demoMoveTo = (x, y) => {
    dot.style.opacity = "1";
    dot.style.left = x + "px";
    dot.style.top = y + "px";
  };
  window.__demoHideCursor = () => {
    dot.style.opacity = "0";
  };
  window.__demoRipple = (x, y) => {
    const r = document.createElement("div");
    r.className = "__demo_ripple";
    r.style.left = x + "px";
    r.style.top = y + "px";
    document.body.appendChild(r);
    setTimeout(() => r.remove(), 600);
  };
})();`;

async function waitForCondition(client, expr, timeoutMs = 20000, intervalMs = 100) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const ok = await client.evaluate(`Boolean(${expr})`);
    if (ok) return true;
    await sleep(intervalMs);
  }
  return false;
}

async function moveAndClick(client, selector, waitBeforeClick = 480) {
  const point = await client.evaluate(`(() => {
    const el = document.querySelector(${JSON.stringify(selector)});
    if (!el) return null;
    const rect = el.getBoundingClientRect();
    return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
  })()`);
  if (!point) {
    throw new Error(`找不到目标元素: ${selector}`);
  }
  await client.evaluate(`window.__demoMoveTo(${point.x}, ${point.y})`);
  await sleep(waitBeforeClick);
  await client.evaluate(`window.__demoRipple(${point.x}, ${point.y})`);
  await sleep(110);
  await client.evaluate(`(() => {
    const el = document.querySelector(${JSON.stringify(selector)});
    if (el) el.click();
  })()`);
  await sleep(220);
}

async function smoothScrollTo(client, targetTop, steps = 32, stepMs = 58) {
  const startTop = await client.evaluate(
    `document.getElementById("message-stream").scrollTop`
  );
  const delta = targetTop - startTop;
  if (Math.abs(delta) < 2) return;
  for (let i = 1; i <= steps; i += 1) {
    const t = i / steps;
    // cubic ease-in-out
    const eased = t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
    const nextTop = startTop + delta * eased;
    await client.evaluate(
      `document.getElementById("message-stream").scrollTop = ${nextTop}`
    );
    await sleep(stepMs);
  }
}

async function writeFfconcat(outDir, frames) {
  const lines = ["ffconcat version 1.0"];
  for (let i = 0; i < frames.length; i += 1) {
    const current = frames[i];
    lines.push(`file '${current.name}'`);
    let durationSec = 0.08;
    if (i < frames.length - 1) {
      durationSec = (frames[i + 1].tMs - current.tMs) / 1000;
    }
    durationSec = Math.max(0.04, Math.min(0.5, durationSec));
    lines.push(`duration ${durationSec.toFixed(4)}`);
  }
  if (frames.length > 0) {
    // 末帧重复一行避免 FFmpeg concat 截断最后一帧时长
    lines.push(`file '${frames[frames.length - 1].name}'`);
  }
  const concatPath = path.join(outDir, "frames.ffconcat");
  fs.writeFileSync(concatPath, lines.join("\n") + "\n", "utf8");
  return concatPath;
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  fs.mkdirSync(opts.outDir, { recursive: true });
  if (opts.preview) {
    fs.mkdirSync(path.dirname(opts.preview), { recursive: true });
  }

  const debugPort = await getFreePort();
  const profileDir = fs.mkdtempSync(path.join(os.tmpdir(), "ops-agent-cdp-"));

  const chromeArgs = [
    "--headless=new",
    "--disable-gpu",
    "--no-sandbox",
    "--hide-scrollbars",
    "--disable-extensions",
    "--disable-dev-shm-usage",
    "--no-first-run",
    "--no-default-browser-check",
    "--force-device-scale-factor=1",
    `--window-size=${opts.width},${opts.height}`,
    `--remote-debugging-port=${debugPort}`,
    `--user-data-dir=${profileDir}`,
    "about:blank",
  ];

  const chromeProc = spawn(opts.chrome, chromeArgs, {
    stdio: ["ignore", "ignore", "pipe"],
  });
  let chromeStderr = "";
  chromeProc.stderr.on("data", (chunk) => {
    chromeStderr += chunk.toString("utf8");
  });

  let client = null;
  const frames = [];
  let capturing = true;
  let captureTask = null;

  try {
    const wsUrl = await waitForPageTarget(debugPort, 20000);
    client = new CDPClient(wsUrl);
    await client.connect();

    await client.send("Page.enable");
    await client.send("Runtime.enable");
    await client.send("Emulation.setDeviceMetricsOverride", {
      width: opts.width,
      height: opts.height,
      deviceScaleFactor: 1,
      mobile: false,
    });
    await client.send("Page.navigate", { url: opts.url });

    const ready = await waitForCondition(
      client,
      `document.querySelector("#llm-badge.badge-ok") && /^\\d+$/.test((document.getElementById("tools-count")?.textContent || "").trim())`,
      15000,
      100
    );
    if (!ready) {
      throw new Error("页面未能及时就绪（LLM 状态徽章或工具计数未加载）");
    }

    await client.evaluate(CURSOR_SCRIPT);
    await sleep(250);

    // 启动后台连续帧采集
    const startMs = Date.now();
    captureTask = (async () => {
      let idx = 1;
      while (capturing) {
        const shotStart = Date.now();
        try {
          const res = await client.send("Page.captureScreenshot", {
            format: "png",
          });
          if (res && res.data) {
            const name = `frame_${String(idx).padStart(5, "0")}.png`;
            fs.writeFileSync(
              path.join(opts.outDir, name),
              Buffer.from(res.data, "base64")
            );
            frames.push({ name, tMs: shotStart - startMs });
            idx += 1;
          }
        } catch (err) {
          if (capturing) {
            throw err;
          }
          break;
        }
        const elapsed = Date.now() - shotStart;
        const waitMs = Math.max(0, 70 - elapsed);
        if (waitMs > 0) await sleep(waitMs);
      }
    })();

    // 分镜 1：0.0s - 1.8s 展示干净初始界面
    await sleep(1800);

    // 分镜 2：1.8s - 4.5s 打开已注册工具弹窗展示 5 个只读工具 Schema，再关闭
    await moveAndClick(client, "#tools-button", 520);
    await waitForCondition(client, `!document.getElementById("tools-modal").hidden`, 5000, 80);
    await sleep(1550);
    await moveAndClick(client, "#tools-close", 460);
    await sleep(350);

    // 分镜 3：点击左侧第 1 张快速演示卡片填入提问，再点击发送按钮触发真实分析流程
    await moveAndClick(client, ".prompt-card", 540);
    await sleep(600);
    await moveAndClick(client, "#send-button", 520);
    await client.evaluate(`window.__demoHideCursor()`);

    // 分镜 4：等待 Thought 出现后自动展开，展示实时多步思维链与工具卡片执行
    const thoughtAppeared = await waitForCondition(
      client,
      `document.querySelector("details.thought summary")`,
      12000,
      80
    );
    if (!thoughtAppeared) {
      throw new Error("未检测到 Thought 推理过程折叠块");
    }
    await client.evaluate(`(() => {
      const d = document.querySelector("details.thought");
      if (d) d.open = true;
    })()`);

    // 等待第 1 张工具卡片完成
    const tool1Ok = await waitForCondition(
      client,
      `document.querySelectorAll(".tool-card .status-pill.ok").length >= 1`,
      15000,
      100
    );
    if (!tool1Ok) {
      throw new Error("未检测到第 1 张工具卡片完成 (ok)");
    }
    await sleep(350);

    // 滚动到最新工具卡片位置
    await client.evaluate(`(() => {
      const s = document.getElementById("message-stream");
      s.scrollTop = s.scrollHeight;
    })()`);

    // 等待第 2 张工具卡片完成
    const tool2Ok = await waitForCondition(
      client,
      `document.querySelectorAll(".tool-card .status-pill.ok").length >= 2`,
      15000,
      100
    );
    if (!tool2Ok) {
      throw new Error("未检测到第 2 张工具卡片完成 (ok)");
    }

    // 等待最终回答 Markdown 表格渲染完毕
    const answerReady = await waitForCondition(
      client,
      `(() => {
        const b = document.querySelector(".message.message-assistant .bubble:not(.typing)");
        return Boolean(b && b.textContent.includes("告警概览") && b.querySelector("table"));
      })()`,
      15000,
      100
    );
    if (!answerReady) {
      throw new Error("未能在超时时间内检测到完整的最终值班日报输出");
    }

    await sleep(900);

    // 分镜 5：先展示顶部（Thought 展开 + 第 1 张工具卡片）
    await smoothScrollTo(client, 0, 22, 42);
    await sleep(1250);

    // 平滑滚动到底部完整展示违规外联 Markdown 表格、7 条未闭环告警与处置建议
    const maxScroll = await client.evaluate(`(() => {
      const s = document.getElementById("message-stream");
      return Math.max(0, s.scrollHeight - s.clientHeight);
    })()`);
    await smoothScrollTo(client, maxScroll, 34, 58);
    await sleep(550);

    // 拍高清封面截图（不含虚拟光标）
    if (opts.preview) {
      const previewShot = await client.send("Page.captureScreenshot", {
        format: "png",
      });
      if (previewShot && previewShot.data) {
        fs.writeFileSync(opts.preview, Buffer.from(previewShot.data, "base64"));
      }
    }

    // 底部定格停留
    await sleep(1800);

    capturing = false;
    await captureTask;

    const totalSec =
      frames.length > 1 ? (frames[frames.length - 1].tMs - frames[0].tMs) / 1000 : 0;
    const concatPath = await writeFfconcat(opts.outDir, frames);

    console.log(
      JSON.stringify({
        ok: true,
        frames: frames.length,
        durationSec: Number(totalSec.toFixed(2)),
        concatPath,
        preview: opts.preview || null,
      })
    );
  } catch (err) {
    capturing = false;
    if (captureTask) {
      try {
        await captureTask;
      } catch {
        // 忽略后台采集任务中断错误
      }
    }
    const detail = chromeStderr.trim() ? `\nChrome stderr:\n${chromeStderr.slice(-800)}` : "";
    console.error(`[CDP 错误] ${err.message}${detail}`);
    process.exitCode = 1;
  } finally {
    if (client) client.close();
    try {
      chromeProc.kill();
    } catch {
      // 忽略杀进程异常
    }
    await sleep(200);
    try {
      fs.rmSync(profileDir, { recursive: true, force: true });
    } catch {
      // 忽略临时目录清理异常
    }
  }
}

main();
