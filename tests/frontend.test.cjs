// 用 Node 内置测试器验证竞态。通过测试环境导出闭包中的函数，不改变生产页面。
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const read = name => fs.readFileSync(path.join(__dirname, "../web/static", name), "utf8");
const source = read("app.js");
const html = read("index.html");

function element() {
  return {
    style: {}, dataset: {}, listeners: {}, textContent: "", value: "", children: [],
    classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } },
    focus() {}, remove() {}, querySelector() { return null; },
    addEventListener(type, fn) { this.listeners[type] = fn; },
    appendChild(node) { this.children.push(node); node.parentNode = this; },
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren() { this.children = []; },
    insertBefore(node) { this.appendChild(node); },
    hasAttribute(key) { return key === "data-older" && "older" in this.dataset; },
  };
}

function setup() {
  const dom = new Map();
  const document = {
    ...element(), querySelectorAll: () => [], createElement: element, createTextNode: element,
    getElementById(id) {
      assert.ok(html.includes('id="' + id + '"'), "缺失 HTML 元素 " + id);
      if (!dom.has(id)) dom.set(id, element());
      return dom.get(id);
    },
  };
  const env = vm.createContext({
    document, window: { confirm: () => true }, AbortController, TextDecoder, Headers,
    setTimeout() {}, clearTimeout() {}, setInterval() {},
  });
  vm.runInContext(source.replace(/^  initialize\(\);$/m,
    "  globalThis.api = { el, state, renderMarkdown, openSession, deleteSession, sendMessage, setLlmMode, " +
    "applyLlmHealth, loadHealth, loadLlmConfig, saveLlmConfig, apiFetch };"), env, { timeout: 1000 });
  return env;
}

const response = data => ({ ok: true, text: async () => JSON.stringify(data) });
const session = id => response({ id, title: id, messages: [], tool_runs: [] });
const submit = { preventDefault() {} };
function gate() {
  let release;
  const wait = new Promise(resolve => { release = resolve; });
  return { wait, release };
}

test("Markdown 各种换行均能前进，内容与代码语言均转义", () => {
  const env = setup();
  for (const sep of ["\n", "\r\n", "\r", "\u2028", "\u2029"]) {
    env.sample = "# 标题" + sep + "正文";
    const out = vm.runInContext("api.renderMarkdown(sample)", env, { timeout: 500 });
    assert.equal(out, "<h1>标题</h1>\n<p>正文</p>");
  }
  const render = env.api.renderMarkdown;
  assert.ok(!render("<small>文字</small>").includes("<small>"));
  assert.ok(!render("[非网页](file:///sample)").includes("<a "));
  assert.ok(render("[站点](https://example.invalid/)").includes('rel="noreferrer"'));
  assert.ok(render('| 时间 | 主机 |\n|---|---|\n| 12 | abc |').includes("<td>abc</td>"));
  assert.ok(render('```a"b\n<code>\n').includes('a&quot;b'));
});

test("切换会话中止旧请求，迟到的 SSE 内容和结束事件不得覆盖新会话", async () => {
  const env = setup();
  const { state, el, sendMessage, openSession } = env.api;
  const active = gate(), late = gate();
  let signal;
  env.fetch = async (url, options) => {
    if (url === "/api/chat") {
      signal = options.signal;
      let n = 0;
      return { ok: true, body: { getReader() { return { async read() {
        const bytes = text => ({ done: false, value: new TextEncoder().encode(text) });
        if (n++ === 0) return bytes('data: {"type":"session","session_id":"A"}\n\n');
        if (n === 2) {
          active.release();
          await late.wait;
          return bytes('data: {"type":"answer","content":"旧消息"}\n\ndata: {"type":"done"}\n\n');
        }
        return { done: true };
      } }; } } };
    }
    if (url === "/api/sessions/B") return session("B");
    return response({ sessions: [] });
  };
  state.sessionId = "A";
  state.serverConfigVersion = 1;
  const request = sendMessage("问 A");
  await active.wait;
  await openSession("B");
  assert.equal(signal.aborted, true);
  late.release();
  await request;
  assert.equal(state.sessionId, "B");
  assert.equal(el.chatTitle.textContent, "B");
  assert.equal(el.sendButton.disabled, false);
  assert.equal(state.streaming, false);
});

test("较慢的历史请求不得抢回当前会话", async () => {
  const env = setup();
  const late = gate();
  env.fetch = async url => {
    if (url.endsWith("/A")) { await late.wait; return session("A"); }
    if (url.endsWith("/B")) return session("B");
    return response({ sessions: [] });
  };
  const old = env.api.openSession("A");
  await env.api.openSession("B");
  late.release();
  await old;
  assert.equal(env.api.el.chatTitle.textContent, "B");
  assert.equal(env.api.state.sessionId, "B");
});

test("切换地址与本地模式清空密钥，健康状态采用实际选择的模型", () => {
  const { el, setLlmMode, applyLlmHealth } = setup().api;
  setLlmMode("gateway");
  el.llmApiKey.value = "example";
  el.llmBaseUrl.listeners.input();
  assert.equal(el.llmApiKey.value, "");
  el.llmApiKey.value = "example";
  setLlmMode("local");
  assert.equal(el.llmBaseUrl.value, "http://127.0.0.1:8080/v1");
  assert.equal(el.llmApiKey.value, "");
  applyLlmHealth({ok: true, model: "已选模型", models: ["其他", "已选模型"]});
  assert.equal(el.llmText.textContent, "已选模型");
  applyLlmHealth({ok: true, verified: false});
  assert.equal(el.llmText.textContent, "未验证");
});

test("保存模型配置后，过期的健康检查不能覆盖新状态", async () => {
  const env = setup(), late = gate();
  env.fetch = async url => {
    if (url === "/api/health") {
      await late.wait;
      return response({llm: {ok: false}});
    }
    return response({ok: true, config: {provider: "local"}, health: {ok: true, model: "新模型"}});
  };
  const old = env.api.loadHealth();
  await env.api.saveLlmConfig(submit);
  late.release();
  await old;
  assert.equal(env.api.el.llmText.textContent, "新模型");
});

test("登录受限时禁止跨站请求，凭据不落盘，错误令牌可以重试", async () => {
  const env = setup();
  const { el, apiFetch } = env.api;
  el.login.hidden = true;
  env.fetch = async (url, options) => {
    assert.equal(options.mode, "same-origin");
    assert.equal(options.redirect, "error");
    return {status: 401, text: async () => ""};
  };
  await assert.rejects(apiFetch("https://example.invalid/api/sessions"));
  await apiFetch("/api/sessions");
  assert.equal(el.login.hidden, false);
  el.adminToken.value = "非 ASCII";
  await el.loginForm.listeners.submit(submit);
  assert.ok(el.loginError.textContent.includes("ASCII"));
  assert.equal(el.adminToken.value, "");
  assert.doesNotMatch(source, /localStorage|sessionStorage|document\.cookie/);
});

test("删除 A 后立即切换 B，删除响应先返回不得将视图顶回新会话", async () => {
  const env = setup();
  const { state, el, openSession, deleteSession } = env.api;
  const waitB = gate();
  env.fetch = async (url, options) => {
    if (options && options.method === "DELETE" && url.endsWith("/A")) return response({ ok: true });
    if (url.endsWith("/B")) { await waitB.wait; return session("B"); }
    return response({ sessions: [] });
  };
  state.sessionId = "A";
  const openB = openSession("B");
  await deleteSession("A");
  waitB.release();
  await openB;
  assert.equal(state.sessionId, "B");
  assert.equal(el.chatTitle.textContent, "B");
});

test("加载 A 中途删除 A，迟到的历史响应不得复活已删除会话", async () => {
  const env = setup();
  const { state, el, openSession, deleteSession } = env.api;
  const waitA = gate();
  env.fetch = async (url, options) => {
    if (options && options.method === "DELETE" && url.endsWith("/A")) return response({ ok: true });
    if (url.endsWith("/A")) { await waitA.wait; return session("A"); }
    return response({ sessions: [] });
  };
  const openA = openSession("A");
  await deleteSession("A");
  waitA.release();
  await openA;
  assert.equal(state.sessionId, null);
  assert.equal(el.chatTitle.textContent, "新会话");
});

test("加载健康信息不会自动确认新的服务端配置版本", async () => {
  const env = setup();
  const { state, loadHealth } = env.api;
  state.serverConfigVersion = 1;
  env.fetch = async (url) => {
    if (url === "/api/health") {
      return response({ llm: { ok: true, provider: "gateway", model: "gw", config_version: 2 } });
    }
    return response({ sessions: [] });
  };
  await loadHealth();
  assert.equal(state.serverConfigVersion, 1);
});

test("配置接口失败时不发送聊天请求且保留输入", async () => {
  const env = setup();
  const { state, el, sendMessage } = env.api;
  state.serverConfigVersion = null;
  el.input.value = "草稿";
  let chatCalls = 0;
  env.fetch = async (url) => {
    if (url === "/api/llm/config") {
      throw new Error("config failed");
    }
    if (url === "/api/chat") {
      chatCalls += 1;
    }
    return response({ sessions: [] });
  };
  await sendMessage("草稿");
  assert.equal(chatCalls, 0);
  assert.equal(el.input.value, "草稿");
});

test("会话切换后迟到的 409 不覆盖输入与配置版本", async () => {
  const env = setup();
  const { state, el, sendMessage, openSession } = env.api;
  state.serverConfigVersion = 1;
  const ready = gate();
  const late = gate();
  env.fetch = async (url) => {
    if (url === "/api/chat") {
      return {
        ok: false,
        status: 409,
        text: async () => {
          ready.release();
          await late.wait;
          return JSON.stringify({ code: "llm_config_changed", config: { config_version: 2, provider: "gateway", model: "other" } });
        },
      };
    }
    if (url === "/api/sessions/B") {
      return session("B");
    }
    return response({ sessions: [] });
  };
  const pending = sendMessage("旧草稿");
  await ready.wait;
  await openSession("B");
  el.input.value = "新草稿";
  late.release();
  await pending;
  assert.equal(el.input.value, "新草稿");
  assert.equal(state.serverConfigVersion, 1);
});

test("聊天返回 409 llm_config_changed 时更新配置版本、保留输入且不自动重发", async () => {
  const env = setup();
  const { state, el, sendMessage } = env.api;
  let chatCount = 0;
  env.fetch = async (url, options) => {
    if (url === "/api/chat") {
      chatCount += 1;
      const body = JSON.parse(options.body);
      assert.equal(body.expected_config_version, 1);
      return {
        ok: false,
        status: 409,
        text: async () => JSON.stringify({
          ok: false,
          code: "llm_config_changed",
          error: "模型配置已变更",
          config: {
            provider: "gateway",
            base_url: "https://gw.example.com/v1",
            model: "corp-sec",
            config_version: 2,
          },
        }),
      };
    }
    if (url === "/api/health") return response({ llm: { ok: true, provider: "gateway", model: "corp-sec", config_version: 2 } });
    return response({ sessions: [] });
  };
  state.serverConfigVersion = 1;
  await sendMessage("分析内网告警");
  assert.equal(chatCount, 1);
  assert.equal(state.serverConfigVersion, 2);
  assert.equal(el.input.value, "分析内网告警");
  assert.equal(el.llmProviderTag.textContent, "网关");
  assert.equal(state.streaming, false);
});
