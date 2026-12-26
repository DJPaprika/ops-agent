// OpsAgent 四幕全量交互演示录制驱动（Node.js v24 原生 ESM，零第三方依赖）。
// 安全红线：
//   1. 真实外部 API Key 与临时 Ingest Token 仅从环境变量 DEMO_GATEWAY_API_KEY /
//      DEMO_INGEST_TOKEN 读取，不写入磁盘、不通过命令行参数传递。
//   2. 在截屏前注入 DOM 实时脱敏守卫，自动遮罩真实 Key、其尾号 4 位以及临时 Token。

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
    gatewayUrl: "https://api.deepseek.com/v1",
    gatewayModel: "deepseek-flash",
    ingestUrl: "",
    startupLogFile: "",
    chrome: DEFAULT_CHROME,
    width: 1440,
    height: 900,
  };
  for (let i = 0; i < argv.length; i += 1) {
    const key = argv[i];
    const val = argv[i + 1];
    switch (key) {
      case "--url": opts.url = val; i += 1; break;
      case "--out-dir": opts.outDir = val; i += 1; break;
      case "--preview": opts.preview = val; i += 1; break;
      case "--gateway-url": opts.gatewayUrl = val; i += 1; break;
      case "--gateway-model": opts.gatewayModel = val; i += 1; break;
      case "--ingest-url": opts.ingestUrl = val; i += 1; break;
      case "--startup-log-file": opts.startupLogFile = val; i += 1; break;
      case "--chrome": opts.chrome = val; i += 1; break;
      case "--width": opts.width = Number(val); i += 1; break;
      case "--height": opts.height = Number(val); i += 1; break;
      default: break;
    }
  }
  if (!opts.url || !opts.outDir || !opts.ingestUrl) {
    throw new Error("必须指定 --url、--out-dir 和 --ingest-url");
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
      server.close((err) => (err ? reject(err) : resolve(port)));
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
      // 等待调试端口就绪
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
      const onOpen = () => { cleanup(); resolve(); };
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

  send(method, params = {}, timeoutMs = 15000) {
    if (!this.ws || this.ws.readyState !== WebSocket.OPEN) {
      return Promise.reject(new Error("CDP WebSocket 未打开"));
    }
    const id = this.nextId;
    this.nextId += 1;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        if (this.pending.has(id)) {
          this.pending.delete(id);
          reject(new Error(`CDP 调用超时 (${timeoutMs}ms): ${method}`));
        }
      }, timeoutMs);
      this.pending.set(id, {
        resolve: (val) => { clearTimeout(timer); resolve(val); },
        reject: (err) => { clearTimeout(timer); reject(err); },
      });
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
      try { this.ws.close(); } catch { /* 忽略 */ }
    }
  }
}

function buildOverlayAndRedactorScript(secretsToMask) {
  const safeListJson = JSON.stringify(secretsToMask.filter((s) => s && s.length >= 4));
  return `(() => {
    const SECRETS = ${safeListJson};

    function maskString(str) {
      let out = str;
      for (const secret of SECRETS) {
        if (secret && out.includes(secret)) {
          out = out.split(secret).join("••••••••");
        }
      }
      return out;
    }

    function scrubNode(root) {
      if (!root) return;
      const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
      let node = walker.nextNode();
      while (node) {
        const val = node.nodeValue || "";
        const masked = maskString(val);
        if (masked !== val) {
          node.nodeValue = masked;
        }
        node = walker.nextNode();
      }
      if (root.querySelectorAll) {
        root.querySelectorAll("[title]").forEach((el) => {
          const t = el.getAttribute("title") || "";
          const m = maskString(t);
          if (m !== t) el.setAttribute("title", m);
        });
      }
    }

    if (!window.__demoRedactorInstalled) {
      window.__demoRedactorInstalled = true;
      scrubNode(document.body);
      const obs = new MutationObserver(() => scrubNode(document.body));
      obs.observe(document.body, { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ["title"] });
    } else {
      scrubNode(document.body);
    }

    if (!document.getElementById("__demo_style")) {
      const style = document.createElement("style");
      style.id = "__demo_style";
      style.textContent = \`
        #__demo_banner {
          position: fixed;
          top: 8px;
          left: 50%;
          transform: translateX(-50%);
          z-index: 99990;
          padding: 4px 14px;
          border-radius: 999px;
          background: rgba(12, 18, 28, 0.90);
          border: 1px solid rgba(78, 161, 255, 0.48);
          box-shadow: 0 6px 20px rgba(0, 0, 0, 0.45);
          color: #e6edf3;
          font-family: "Segoe UI", "Microsoft YaHei", system-ui, sans-serif;
          font-size: 12px;
          font-weight: 600;
          letter-spacing: 0.3px;
          backdrop-filter: blur(8px);
          pointer-events: none;
          white-space: nowrap;
        }
        #__demo_cursor {
          position: fixed;
          width: 16px;
          height: 16px;
          border-radius: 50%;
          background: rgba(78, 161, 255, 0.25);
          border: 2px solid #4ea1ff;
          box-shadow: 0 2px 10px rgba(78, 161, 255, 0.35);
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
          border: 2.5px solid #4ea1ff;
          background: rgba(78, 161, 255, 0.18);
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
    }

    let banner = document.getElementById("__demo_banner");
    if (!banner) {
      banner = document.createElement("div");
      banner.id = "__demo_banner";
      document.body.appendChild(banner);
    }
    let dot = document.getElementById("__demo_cursor");
    if (!dot) {
      dot = document.createElement("div");
      dot.id = "__demo_cursor";
      document.body.appendChild(dot);
    }

    window.__demoSetBanner = (text) => {
      banner.textContent = text;
      banner.style.opacity = text ? "1" : "0";
    };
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
}

function buildTerminalHtml(lines) {
  const escaped = lines.map((l) =>
    l
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
  );
  return `<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    height: 100vh;
    background: radial-gradient(1100px 580px at 15% -10%, #172334 0%, #0b0f14 58%);
    display: flex;
    align-items: center;
    justify-content: center;
    font-family: "Cascadia Code", "JetBrains Mono", Consolas, monospace;
    color: #e6edf3;
    overflow: hidden;
  }
  .banner {
    position: fixed;
    top: 12px;
    left: 50%;
    transform: translateX(-50%);
    padding: 6px 16px;
    border-radius: 999px;
    background: rgba(12, 18, 28, 0.88);
    border: 1px solid rgba(78, 161, 255, 0.45);
    color: #e6edf3;
    font-family: "Segoe UI", "Microsoft YaHei", system-ui, sans-serif;
    font-size: 12.5px;
    font-weight: 600;
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.42);
  }
  .term {
    width: 1060px;
    border-radius: 14px;
    overflow: hidden;
    background: #0d131c;
    border: 1px solid #2b3648;
    box-shadow: 0 28px 80px rgba(0, 0, 0, 0.65);
  }
  .titlebar {
    height: 40px;
    padding: 0 16px;
    background: #141b26;
    border-bottom: 1px solid #232c38;
    display: flex;
    align-items: center;
    gap: 10px;
    font-family: "Segoe UI", "Microsoft YaHei", system-ui, sans-serif;
    font-size: 12.5px;
    color: #9aa8b8;
  }
  .dots { display: flex; gap: 7px; }
  .dot { width: 11px; height: 11px; border-radius: 50%; }
  .dot.r { background: #f85149; }
  .dot.y { background: #d29922; }
  .dot.g { background: #3fb950; }
  .body {
    min-height: 360px;
    padding: 26px 30px;
    font-size: 16px;
    line-height: 1.85;
    white-space: pre-wrap;
  }
  .line { opacity: 0; transition: opacity 0.2s ease; }
  .line.show { opacity: 1; }
  .prompt { color: #4ea1ff; font-weight: 600; }
  .ok { color: #3fb950; }
  .muted { color: #8b9ab0; }
  .cursor {
    display: inline-block;
    width: 9px;
    height: 18px;
    background: #4ea1ff;
    vertical-align: middle;
    margin-left: 4px;
    animation: blink 0.9s steps(2, start) infinite;
  }
  @keyframes blink { 50% { opacity: 0; } }
</style>
</head>
<body>
  <div class="banner">Step 1/4 · 启动本地服务（PowerShell）</div>
  <div class="term">
    <div class="titlebar">
      <div class="dots"><span class="dot r"></span><span class="dot y"></span><span class="dot g"></span></div>
      <span>Windows PowerShell — D:\\workspace\\ops-agent</span>
    </div>
    <div class="body" id="term-body">
      ${escaped.map((l, idx) => `<div class="line" id="ln-${idx}">${l}</div>`).join("\n")}
      <div class="line show" id="term-caret" style="margin-top:6px;"><span class="prompt">PS&gt;</span><span class="cursor"></span></div>
    </div>
  </div>
  <script>
    window.__showLine = (idx) => {
      const el = document.getElementById("ln-" + idx);
      if (el) el.classList.add("show");
    };
    window.__totalLines = ${escaped.length};
  </script>
</body>
</html>`;
}

async function waitForCondition(client, expr, timeoutMs = 20000, intervalMs = 100) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const ok = await client.evaluate(`Boolean(${expr})`);
    if (ok) return true;
    await sleep(intervalMs);
  }
  return false;
}

async function moveAndClick(client, selector, waitBeforeClick = 460) {
  const point = await client.evaluate(`(() => {
    const el = document.querySelector(${JSON.stringify(selector)});
    if (!el) return null;
    const rect = el.getBoundingClientRect();
    return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
  })()`);
  if (!point) throw new Error(`找不到目标元素: ${selector}`);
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

async function setInputValue(client, selector, value) {
  await client.evaluate(`(() => {
    const el = document.querySelector(${JSON.stringify(selector)});
    if (!el) throw new Error("找不到输入框: ${selector}");
    el.focus();
    el.value = ${JSON.stringify(value)};
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
  })()`);
}

async function smoothScrollTo(client, targetTop, steps = 28, stepMs = 52) {
  const startTop = await client.evaluate(
    `document.getElementById("message-stream").scrollTop`
  );
  const delta = targetTop - startTop;
  if (Math.abs(delta) < 2) return;
  for (let i = 1; i <= steps; i += 1) {
    const t = i / steps;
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
  let totalOut = 0;
  for (let i = 0; i < frames.length; i += 1) {
    const current = frames[i];
    lines.push(`file '${current.name}'`);
    let rawSec = 0.08;
    if (i < frames.length - 1) {
      rawSec = (frames[i + 1].tMs - current.tMs) / 1000;
    }
    const speed = current.speed || 1.0;
    const durationSec = Math.max(0.04, Math.min(0.45, rawSec / speed));
    totalOut += durationSec;
    lines.push(`duration ${durationSec.toFixed(4)}`);
  }
  if (frames.length > 0) {
    lines.push(`file '${frames[frames.length - 1].name}'`);
  }
  const concatPath = path.join(outDir, "frames.ffconcat");
  fs.writeFileSync(concatPath, lines.join("\n") + "\n", "utf8");
  return { concatPath, totalOut };
}

async function main() {
  const opts = parseArgs(process.argv.slice(2));
  const gatewayKey = (process.env.DEMO_GATEWAY_API_KEY || "").trim();
  const ingestToken = (process.env.DEMO_INGEST_TOKEN || "").trim();
  if (!gatewayKey || !ingestToken) {
    throw new Error("缺少环境变量 DEMO_GATEWAY_API_KEY 或 DEMO_INGEST_TOKEN");
  }

  // 构建需在画面上彻底遮罩的敏感串集合（完整 Key、尾号 4 位、前缀片段、临时 Token）
  const maskSecrets = [
    gatewayKey,
    gatewayKey.slice(-4),
    gatewayKey.slice(-6),
    gatewayKey.slice(3, 9),
    ingestToken,
    ingestToken.slice(-4),
  ].filter(Boolean);

  fs.mkdirSync(opts.outDir, { recursive: true });
  if (opts.preview) {
    fs.mkdirSync(path.dirname(opts.preview), { recursive: true });
  }

  const debugPort = await getFreePort();
  const profileDir = fs.mkdtempSync(path.join(os.tmpdir(), "ops-agent-full-cdp-"));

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
  let capturePaused = false;
  let captureSpeed = 1.0;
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

    // 读取真实启动日志（并对 Token 与路径做展示脱敏）
    let startupLines = [
      "[信息] OpsAgent 已启动: http://127.0.0.1:8090",
      "[信息] 按 Ctrl+C 停止服务",
    ];
    if (opts.startupLogFile && fs.existsSync(opts.startupLogFile)) {
      const rawLog = fs.readFileSync(opts.startupLogFile, "utf8");
      const parsed = rawLog
        .split(/\r?\n/)
        .map((l) => l.trim())
        .filter((l) => l.length > 0 && l.includes("[信息]"));
      if (parsed.length > 0) startupLines = parsed;
    }

    const terminalLines = [
      "PS D:\\workspace\\ops-agent> $env:OPS_AGENT_INGEST_TOKEN = \"••••••••••••\"",
      "PS D:\\workspace\\ops-agent> python app.py",
      ...startupLines,
      "[信息] EDR Webhook 接入已启用: POST /api/ingest/alerts",
      "[信息] 控制台就绪，正在打开浏览器 http://127.0.0.1:8090 …",
    ];
    const termDataUrl =
      "data:text/html;charset=utf-8," +
      encodeURIComponent(buildTerminalHtml(terminalLines));

    // 先导航到终端页面并等待完全渲染，再启动连续截屏（避免导航前并发截屏挂起）
    await client.send("Page.navigate", { url: termDataUrl });
    await waitForCondition(
      client,
      `document.readyState === "complete" && typeof window.__showLine === "function"`,
      10000,
      80
    );
    await sleep(180);

    // 启动后台连续帧采集（单帧带超时保护，导航切换期间自动暂停）
    const startMs = Date.now();
    captureTask = (async () => {
      let idx = 1;
      while (capturing) {
        if (capturePaused) {
          await sleep(80);
          continue;
        }
        const shotStart = Date.now();
        try {
          const res = await client.send(
            "Page.captureScreenshot",
            { format: "png" },
            5000
          );
          if (res && res.data) {
            const name = `frame_${String(idx).padStart(5, "0")}.png`;
            fs.writeFileSync(
              path.join(opts.outDir, name),
              Buffer.from(res.data, "base64")
            );
            frames.push({ name, tMs: shotStart - startMs, speed: captureSpeed });
            idx += 1;
          }
        } catch (err) {
          if (!capturing) break;
          // 偶发导航/切换瞬间截屏超时直接跳过本帧，不拖垮录制
          if (String(err.message || "").includes("超时")) {
            await sleep(100);
            continue;
          }
          throw err;
        }
        const elapsed = Date.now() - shotStart;
        const waitMs = Math.max(0, 80 - elapsed);
        if (waitMs > 0) await sleep(waitMs);
      }
    })();

    // ============== Step 1/4 · 启动本地服务终端画面 ==============
    for (let i = 0; i < terminalLines.length; i += 1) {
      await client.evaluate(`window.__showLine(${i})`);
      await sleep(i < 2 ? 850 : 650);
    }
    await sleep(2600);

    // ============== Step 2/4 · 内置 Sample 告警分析（本地模型） ==============
    capturePaused = true;
    await sleep(160);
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

    await client.evaluate(buildOverlayAndRedactorScript(maskSecrets));
    await client.evaluate(
      `window.__demoSetBanner("Step 2/4 · 本地模型分析内置 Sample 告警")`
    );
    capturePaused = false;
    await sleep(1800);

    // 点击第 1 张快速演示卡片并发送
    await moveAndClick(client, ".prompt-card", 480);
    await sleep(1100);
    await moveAndClick(client, "#send-button", 450);
    await client.evaluate(`window.__demoHideCursor()`);

    const thought1 = await waitForCondition(
      client,
      `document.querySelector("details.thought summary")`,
      12000,
      80
    );
    if (thought1) {
      await client.evaluate(`(() => {
        const d = document.querySelector("details.thought");
        if (d) d.open = true;
      })()`);
    }

    const sampleDone = await waitForCondition(
      client,
      `(() => {
        const okCount = document.querySelectorAll(".tool-card .status-pill.ok").length;
        const b = document.querySelector(".message.message-assistant .bubble:not(.typing)");
        return okCount >= 2 && Boolean(b && b.textContent.includes("告警概览") && b.querySelector("table"));
      })()`,
      25000,
      120
    );
    if (!sampleDone) {
      throw new Error("Step 2 Sample 告警分析未能在超时时间内完成");
    }

    // 先展示 Thought 与两张工具卡片，再慢速滑至底部展示完整 Markdown 表格与处置建议
    await smoothScrollTo(client, 0, 22, 48);
    await sleep(1800);

    const maxScroll1 = await client.evaluate(`(() => {
      const s = document.getElementById("message-stream");
      return Math.max(0, s.scrollHeight - s.clientHeight);
    })()`);
    await smoothScrollTo(client, maxScroll1, 34, 65);
    await sleep(3200);

    // ============== Step 3/4 · 热切换外部网关 API Key ==============
    await client.evaluate(
      `window.__demoSetBanner("Step 3/4 · 热切换外部网关 API Key（已打码）")`
    );
    await moveAndClick(client, "#llm-config-button", 480);
    await waitForCondition(client, `!document.getElementById("llm-modal").hidden`, 5000, 80);
    await sleep(900);

    await moveAndClick(client, "#llm-mode-gateway", 440);
    await setInputValue(client, "#llm-base-url", opts.gatewayUrl);
    await sleep(300);
    await setInputValue(client, "#llm-api-key", gatewayKey);
    await sleep(300);
    await setInputValue(client, "#llm-model", opts.gatewayModel);
    await sleep(2800);

    await moveAndClick(client, "#llm-save", 450);

    // 等待真实连通外部网关并返回健康检测成功，弹窗关闭且标签变为「网关」
    const switchedOk = await waitForCondition(
      client,
      `document.getElementById("llm-modal").hidden && document.getElementById("llm-provider-tag")?.textContent.trim() === "网关" && Boolean(document.querySelector("#llm-badge.badge-ok"))`,
      30000,
      150
    );
    if (!switchedOk) {
      const badgeText = await client.evaluate(`document.getElementById("llm-text")?.textContent || ""`);
      const toastText = await client.evaluate(`document.getElementById("toast")?.textContent || ""`);
      throw new Error(`外部网关切换失败：badge=${badgeText}, toast=${toastText}`);
    }
    await client.evaluate(`window.__demoHideCursor()`);
    await sleep(2600);

    // ============== Step 4/4 · EDR Webhook 推送与外部大模型真实研判 ==============
    await client.evaluate(
      `window.__demoSetBanner("Step 4/4 · EDR Webhook 推送与外部模型实时研判")`
    );

    const edrPayload = {
      source: "tianqing_demo",
      alerts: [
        {
          timestamp: "2026-12-26 23:18:10",
          主机: "KM-IV-PC088",
          ip: "10.12.34.88",
          告警类型: "违规外联",
          严重程度: "高",
          处理状态: "未闭环",
          详情: "终端检测到通过手机热点访问外部地址 203.0.113.88:443，已触发阻断待确认责任人",
        },
        {
          timestamp: "2026-12-26 23:19:42",
          host: "KM-V-SRV012",
          ip: "10.12.60.12",
          alert_type: "病毒木马查杀",
          severity: "高",
          status: "处理中",
          virus_name: "Trojan.Win32.Dropper",
          action_result: "已隔离待复扫",
        },
        {
          timestamp: "2026-12-26 23:20:55",
          host: "KM-IV-PC041",
          ip: "10.12.34.41",
          alert_type: "绕过准入认证",
          severity: "中",
          status: "未闭环",
          detail: "终端修改本地网络接口配置绕过准入客户端接入办公网",
        },
      ],
    };

    const ingestRes = await fetch(opts.ingestUrl, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${ingestToken}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify(edrPayload),
    });
    if (!ingestRes.ok) {
      const errBody = await ingestRes.text();
      throw new Error(`EDR 告警推送失败 HTTP ${ingestRes.status}: ${errBody}`);
    }

    await moveAndClick(client, "#new-session-button", 420);
    await sleep(250);
    await moveAndClick(client, "#ingest-button", 480);
    await waitForCondition(client, `!document.getElementById("ingest-modal").hidden`, 5000, 80);
    const hasFile = await waitForCondition(
      client,
      `document.querySelectorAll(".ingest-analyze-btn").length >= 1`,
      6000,
      100
    );
    if (!hasFile) {
      throw new Error("EDR 接入弹窗未展示刚刚推送的告警文件");
    }
    await sleep(3500);

    // 点击「分析此文件」自动填入提示词，停留看清后再发送给真实外部大模型
    await moveAndClick(client, ".ingest-analyze-btn", 480);
    await sleep(1300);
    await moveAndClick(client, "#send-button", 450);
    await client.evaluate(`window.__demoHideCursor()`);

    // 真实外部模型推理等待段采用 2.0× 倍速，保持自然清晰
    captureSpeed = 2.0;

    const edrDone = await waitForCondition(
      client,
      `(() => {
        const d = document.querySelector("details.thought");
        if (d && !d.open) d.open = true;
        const okTools = document.querySelectorAll(".tool-card .status-pill.ok").length;
        const b = document.querySelector(".message.message-assistant .bubble:not(.typing)");
        return okTools >= 1 && Boolean(b && b.textContent.trim().length > 80);
      })()`,
      95000,
      180
    );
    captureSpeed = 1.0;

    if (!edrDone) {
      throw new Error("Step 4 外部大模型 EDR 告警研判超时或未调用只读工具");
    }

    await sleep(500);

    // 三段式从容浏览：顶部工具卡片 -> 中段研判概览 -> 底部处置建议与定格
    await smoothScrollTo(client, 0, 22, 48);
    await sleep(2800);

    const maxScroll2 = await client.evaluate(`(() => {
      const s = document.getElementById("message-stream");
      return Math.max(0, s.scrollHeight - s.clientHeight);
    })()`);
    const midScroll2 = Math.round(maxScroll2 * 0.5);
    await smoothScrollTo(client, midScroll2, 30, 60);
    await sleep(2800);

    await smoothScrollTo(client, maxScroll2, 34, 65);
    await sleep(600);

    // 拍摄静态高清预览图（再执行一次主动脱敏确保万无一失）
    await client.evaluate(buildOverlayAndRedactorScript(maskSecrets));
    await sleep(120);
    if (opts.preview) {
      const previewShot = await client.send("Page.captureScreenshot", { format: "png" });
      if (previewShot && previewShot.data) {
        fs.writeFileSync(opts.preview, Buffer.from(previewShot.data, "base64"));
      }
    }

    await sleep(3500);

    capturing = false;
    await captureTask;

    const { concatPath, totalOut } = await writeFfconcat(opts.outDir, frames);
    console.log(
      JSON.stringify({
        ok: true,
        frames: frames.length,
        durationSec: Number(totalOut.toFixed(2)),
        concatPath,
        preview: opts.preview || null,
      })
    );
  } catch (err) {
    capturing = false;
    if (captureTask) {
      try { await captureTask; } catch { /* 忽略 */ }
    }
    const detail = chromeStderr.trim() ? `\nChrome stderr:\n${chromeStderr.slice(-800)}` : "";
    console.error(`[CDP 错误] ${err.message}${detail}`);
    process.exitCode = 1;
  } finally {
    if (client) client.close();
    try { chromeProc.kill(); } catch { /* 忽略 */ }
    await sleep(200);
    try { fs.rmSync(profileDir, { recursive: true, force: true }); } catch { /* 忽略 */ }
    process.exit(process.exitCode || 0);
  }
}

main();
