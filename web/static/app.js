/* OpsAgent 前端逻辑：会话管理、SSE 流式渲染、Markdown 与工具卡片。 */
(function () {
  "use strict";

  const state = {
    sessionId: null,
    streaming: false,
    tools: [],
    abortController: null,
    llmProvider: "local",
    llmConfig: null,
  };

  const el = {
    stream: document.getElementById("message-stream"),
    composer: document.getElementById("composer"),
    input: document.getElementById("message-input"),
    sendButton: document.getElementById("send-button"),
    newSession: document.getElementById("new-session-button"),
    sessionList: document.getElementById("session-list"),
    chatTitle: document.getElementById("chat-title"),
    chatSubtitle: document.getElementById("chat-subtitle"),
    llmBadge: document.getElementById("llm-badge"),
    llmText: document.getElementById("llm-text"),
    llmProviderTag: document.getElementById("llm-provider-tag"),
    llmConfigButton: document.getElementById("llm-config-button"),
    llmModal: document.getElementById("llm-modal"),
    llmClose: document.getElementById("llm-close"),
    llmCancel: document.getElementById("llm-cancel"),
    llmForm: document.getElementById("llm-form"),
    llmModeLocal: document.getElementById("llm-mode-local"),
    llmModeGateway: document.getElementById("llm-mode-gateway"),
    llmBaseUrl: document.getElementById("llm-base-url"),
    llmApiKey: document.getElementById("llm-api-key"),
    llmKeyHint: document.getElementById("llm-key-hint"),
    llmModel: document.getElementById("llm-model"),
    llmTemperature: document.getElementById("llm-temperature"),
    llmTimeout: document.getElementById("llm-timeout"),
    llmResetLocal: document.getElementById("llm-reset-local"),
    llmSave: document.getElementById("llm-save"),
    ingestButton: document.getElementById("ingest-button"),
    ingestCount: document.getElementById("ingest-count"),
    ingestModal: document.getElementById("ingest-modal"),
    ingestClose: document.getElementById("ingest-close"),
    ingestTokenBadge: document.getElementById("ingest-token-badge"),
    ingestTokenText: document.getElementById("ingest-token-text"),
    ingestTokenTip: document.getElementById("ingest-token-tip"),
    ingestFilesList: document.getElementById("ingest-files-list"),
    ingestRefresh: document.getElementById("ingest-refresh"),
    ingestCopyCurl: document.getElementById("ingest-copy-curl"),
    ingestCurlSample: document.getElementById("ingest-curl-sample"),
    toolsButton: document.getElementById("tools-button"),
    toolsCount: document.getElementById("tools-count"),
    toolsModal: document.getElementById("tools-modal"),
    toolsBody: document.getElementById("tools-body"),
    toolsClose: document.getElementById("tools-close"),
    toast: document.getElementById("toast"),
    sidebar: document.getElementById("sidebar"),
    menuButton: document.getElementById("menu-button"),
  };

  /* ---------- 通用工具 ---------- */

  function escapeHtml(text) {
    return String(text == null ? "" : text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  let toastTimer = null;
  function showToast(message, isError) {
    el.toast.textContent = message;
    el.toast.classList.toggle("error", Boolean(isError));
    el.toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      el.toast.hidden = true;
    }, 4000);
  }

  async function requestJSON(url, options) {
    const response = await fetch(url, options);
    const text = await response.text();
    let data = null;
    if (text) {
      try {
        data = JSON.parse(text);
      } catch (err) {
        data = null;
      }
    }
    if (!response.ok) {
      const message = (data && (data.error || data.message)) || "HTTP " + response.status;
      throw new Error(message);
    }
    return data;
  }

  function scrollToBottom(force) {
    const nearBottom =
      el.stream.scrollHeight - el.stream.scrollTop - el.stream.clientHeight < 160;
    if (force || nearBottom) {
      el.stream.scrollTop = el.stream.scrollHeight;
    }
  }

  /* ---------- 轻量 Markdown 渲染 ---------- */

  function renderInline(text) {
    let out = escapeHtml(text);
    out = out.replace(/`([^`]+)`/g, "<code>$1</code>");
    out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    out = out.replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");
    out = out.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noreferrer">$1</a>');
    return out;
  }

  function renderTable(rows) {
    const header = rows[0];
    const body = rows.slice(2);
    let html = "<table><thead><tr>";
    header.forEach(function (cell) {
      html += "<th>" + renderInline(cell.trim()) + "</th>";
    });
    html += "</tr></thead><tbody>";
    body.forEach(function (row) {
      html += "<tr>";
      row.forEach(function (cell) {
        html += "<td>" + renderInline(cell.trim()) + "</td>";
      });
      html += "</tr>";
    });
    html += "</tbody></table>";
    return html;
  }

  function splitRow(line) {
    return line
      .trim()
      .replace(/^\||\|$/g, "")
      .split("|");
  }

  function renderMarkdown(source) {
    const lines = String(source == null ? "" : source).replace(/\r\n/g, "\n").split("\n");
    const html = [];
    let i = 0;

    while (i < lines.length) {
      const line = lines[i];

      if (/^\s*```/.test(line)) {
        const lang = line.trim().slice(3).trim();
        const buffer = [];
        i += 1;
        while (i < lines.length && !/^\s*```/.test(lines[i])) {
          buffer.push(lines[i]);
          i += 1;
        }
        i += 1;
        html.push(
          '<pre><code data-lang="' +
            escapeHtml(lang) +
            '">' +
            escapeHtml(buffer.join("\n")) +
            "</code></pre>"
        );
        continue;
      }

      if (/^\s*$/.test(line)) {
        i += 1;
        continue;
      }

      const heading = /^(#{1,4})\s+(.*)$/.exec(line);
      if (heading) {
        const level = heading[1].length;
        html.push("<h" + level + ">" + renderInline(heading[2]) + "</h" + level + ">");
        i += 1;
        continue;
      }

      if (/^\s*([-*_])\s*\1\s*\1[\s\-*_]*$/.test(line)) {
        html.push("<hr />");
        i += 1;
        continue;
      }

      if (/^\s*>\s?/.test(line)) {
        const buffer = [];
        while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
          buffer.push(lines[i].replace(/^\s*>\s?/, ""));
          i += 1;
        }
        html.push("<blockquote>" + renderInline(buffer.join(" ")) + "</blockquote>");
        continue;
      }

      if (/^\s*\|.*\|\s*$/.test(line) && i + 1 < lines.length && /^\s*\|?[\s:|-]+\|[\s:|-]*$/.test(lines[i + 1])) {
        const rows = [];
        while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) {
          rows.push(splitRow(lines[i]));
          i += 1;
        }
        if (rows.length >= 2) {
          html.push(renderTable(rows));
        }
        continue;
      }

      if (/^\s*[-*+]\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
          items.push(lines[i].replace(/^\s*[-*+]\s+/, ""));
          i += 1;
        }
        html.push(
          "<ul>" +
            items.map(function (item) { return "<li>" + renderInline(item) + "</li>"; }).join("") +
            "</ul>"
        );
        continue;
      }

      if (/^\s*\d+[.)]\s+/.test(line)) {
        const items = [];
        while (i < lines.length && /^\s*\d+[.)]\s+/.test(lines[i])) {
          items.push(lines[i].replace(/^\s*\d+[.)]\s+/, ""));
          i += 1;
        }
        html.push(
          "<ol>" +
            items.map(function (item) { return "<li>" + renderInline(item) + "</li>"; }).join("") +
            "</ol>"
        );
        continue;
      }

      const paragraph = [];
      while (
        i < lines.length &&
        !/^\s*$/.test(lines[i]) &&
        !/^\s*```/.test(lines[i]) &&
        !/^#{1,4}\s+/.test(lines[i]) &&
        !/^\s*[-*+]\s+/.test(lines[i]) &&
        !/^\s*\d+[.)]\s+/.test(lines[i]) &&
        !/^\s*>\s?/.test(lines[i])
      ) {
        paragraph.push(lines[i]);
        i += 1;
      }
      html.push("<p>" + renderInline(paragraph.join(" ")) + "</p>");
    }

    return html.join("\n");
  }

  /* ---------- 消息渲染 ---------- */

  function createMessage(role, label) {
    const wrapper = document.createElement("article");
    wrapper.className = "message message-" + role;
    const roleLine = document.createElement("div");
    roleLine.className = "message-role";
    const chip = document.createElement("span");
    chip.className = "role-chip";
    chip.textContent = role === "user" ? "你" : "AI";
    roleLine.appendChild(chip);
    roleLine.appendChild(document.createTextNode(label));
    wrapper.appendChild(roleLine);
    el.stream.appendChild(wrapper);
    scrollToBottom(true);
    return wrapper;
  }

  function appendUserMessage(text) {
    const wrapper = createMessage("user", "USER");
    const bubble = document.createElement("div");
    bubble.className = "bubble";
    bubble.innerHTML = renderMarkdown(text);
    wrapper.appendChild(bubble);
    return wrapper;
  }

  function appendAssistantMessage() {
    const wrapper = createMessage("assistant", "OPSAGENT");
    const bubble = document.createElement("div");
    bubble.className = "bubble typing";
    bubble.innerHTML = "<p>正在分析…</p>";
    wrapper.appendChild(bubble);
    return { wrapper: wrapper, bubble: bubble, thought: null, tools: new Map() };
  }

  function ensureThoughtBlock(ctx, step) {
    if (!ctx.thought) {
      const details = document.createElement("details");
      details.className = "thought";
      details.open = false;
      const summary = document.createElement("summary");
      summary.textContent = "Thought · 推理过程";
      const body = document.createElement("div");
      body.className = "thought-body";
      details.appendChild(summary);
      details.appendChild(body);
      ctx.wrapper.insertBefore(details, ctx.bubble);
      ctx.thought = { details: details, body: body, text: "" };
    }
    if (step) {
      ctx.thought.body.dataset.step = String(step);
    }
    return ctx.thought;
  }

  function renderArguments(args) {
    try {
      return JSON.stringify(args, null, 2);
    } catch (err) {
      return String(args);
    }
  }

  function ensureToolCard(ctx, event) {
    const key = event.id || event.name + ":" + event.step;
    if (ctx.tools.has(key)) {
      return ctx.tools.get(key);
    }
    const card = document.createElement("section");
    card.className = "tool-card pending";

    const header = document.createElement("header");
    header.className = "tool-card-header";
    const spinner = document.createElement("span");
    spinner.className = "spinner";
    header.appendChild(spinner);

    const name = document.createElement("span");
    name.className = "tool-name";
    name.textContent = event.name || "tool";
    header.appendChild(name);

    const step = document.createElement("span");
    step.className = "tool-step";
    step.textContent = "step " + (event.step || "-");
    header.appendChild(step);

    const pill = document.createElement("span");
    pill.className = "status-pill";
    pill.textContent = "running";
    header.appendChild(pill);

    card.appendChild(header);

    const body = document.createElement("div");
    body.className = "tool-card-body";

    const argsLabel = document.createElement("div");
    argsLabel.className = "tool-block-label";
    argsLabel.textContent = "Arguments";
    body.appendChild(argsLabel);

    const argsPre = document.createElement("pre");
    argsPre.textContent = renderArguments(event.arguments || {});
    body.appendChild(argsPre);

    card.appendChild(body);
    ctx.wrapper.insertBefore(card, ctx.bubble);
    scrollToBottom(false);

    const entry = { card: card, body: body, pill: pill, spinner: spinner };
    ctx.tools.set(key, entry);
    return entry;
  }

  function updateToolCard(ctx, event) {
    const entry = ensureToolCard(ctx, event);
    entry.card.classList.remove("pending");
    entry.spinner.remove();
    const result = event.result || {};
    const ok = result.ok !== false;
    entry.pill.className = "status-pill " + (ok ? "ok" : "error");
    entry.pill.textContent = ok ? "ok" : "error";

    if (typeof event.duration_ms === "number") {
      const duration = document.createElement("span");
      duration.className = "duration";
      duration.textContent = event.duration_ms + " ms";
      entry.pill.parentNode.insertBefore(duration, entry.pill);
    }

    const obsLabel = document.createElement("div");
    obsLabel.className = "tool-block-label";
    obsLabel.textContent = "Observation";
    entry.body.appendChild(obsLabel);

    const obsPre = document.createElement("pre");
    let text = renderArguments(result);
    if (text.length > 4000) {
      text = text.slice(0, 4000) + "\n… [truncated]";
    }
    obsPre.textContent = text;
    entry.body.appendChild(obsPre);
    scrollToBottom(false);
  }

  function finishAssistantMessage(ctx, answer) {
    ctx.bubble.classList.remove("typing");
    ctx.bubble.innerHTML = answer ? renderMarkdown(answer) : "<p>（无输出）</p>";
    scrollToBottom(false);
  }

  /* ---------- 会话 ---------- */

  function formatTime(iso) {
    if (!iso) return "";
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return iso;
    return date.toLocaleString("zh-CN", { hour12: false });
  }

  async function loadSessions() {
    try {
      const data = await requestJSON("/api/sessions");
      renderSessions((data && data.sessions) || []);
    } catch (err) {
      showToast("会话列表加载失败：" + err.message, true);
    }
  }

  function renderSessions(sessions) {
    el.sessionList.innerHTML = "";
    if (!sessions.length) {
      const empty = document.createElement("li");
      empty.className = "empty-hint";
      empty.textContent = "暂无会话";
      el.sessionList.appendChild(empty);
      return;
    }
    sessions.forEach(function (session) {
      const item = document.createElement("li");
      item.className = "session-item" + (session.id === state.sessionId ? " active" : "");

      const open = document.createElement("button");
      open.type = "button";
      open.className = "session-open";
      open.textContent = session.title || "新会话";
      const meta = document.createElement("span");
      meta.className = "session-meta";
      meta.textContent = formatTime(session.updated_at);
      open.appendChild(meta);
      open.addEventListener("click", function () {
        openSession(session.id);
        el.sidebar.classList.remove("open");
      });

      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "session-delete";
      remove.title = "删除会话";
      remove.textContent = "×";
      remove.addEventListener("click", function (event) {
        event.stopPropagation();
        deleteSession(session.id);
      });

      item.appendChild(open);
      item.appendChild(remove);
      el.sessionList.appendChild(item);
    });
  }

  async function deleteSession(sessionId) {
    if (!window.confirm("确认删除该会话及其消息记录？")) return;
    try {
      await requestJSON("/api/sessions/" + encodeURIComponent(sessionId), { method: "DELETE" });
      if (state.sessionId === sessionId) {
        startNewSession();
      }
      await loadSessions();
      showToast("会话已删除");
    } catch (err) {
      showToast("删除失败：" + err.message, true);
    }
  }

  async function openSession(sessionId) {
    try {
      const session = await requestJSON("/api/sessions/" + encodeURIComponent(sessionId));
      state.sessionId = session.id;
      el.chatTitle.textContent = session.title || "新会话";
      el.chatSubtitle.textContent = "创建于 " + formatTime(session.created_at);
      el.stream.innerHTML = "";

      (session.messages || []).forEach(function (message) {
        if (message.role === "user") {
          appendUserMessage(message.content);
        } else if (message.role === "assistant") {
          const ctx = appendAssistantMessage();
          if (message.reasoning) {
            const thought = ensureThoughtBlock(ctx, null);
            thought.text = message.reasoning;
            thought.body.textContent = message.reasoning;
          }
          finishAssistantMessage(ctx, message.content);
        }
      });

      (session.tool_runs || []).forEach(function (run) {
        // 后端可能返回已解析的 result/arguments，也可能返回 *_json 文本，两种都兼容
        let result = run.result !== undefined ? run.result : run.result_json;
        if (typeof result === "string") {
          try {
            result = JSON.parse(result);
          } catch (err) {
            result = { ok: true, result: result };
          }
        }
        const holder = document.createElement("section");
        holder.className = "tool-card";
        const header = document.createElement("header");
        header.className = "tool-card-header";
        const name = document.createElement("span");
        name.className = "tool-name";
        name.textContent = run.tool_name;
        const step = document.createElement("span");
        step.className = "tool-step";
        step.textContent = "step " + run.step;
        const duration = document.createElement("span");
        duration.className = "duration";
        duration.textContent = run.duration_ms + " ms";
        const pill = document.createElement("span");
        pill.className = "status-pill " + (result && result.ok !== false ? "ok" : "error");
        pill.textContent = result && result.ok !== false ? "ok" : "error";
        header.appendChild(name);
        header.appendChild(step);
        header.appendChild(duration);
        header.appendChild(pill);
        holder.appendChild(header);

        const body = document.createElement("div");
        body.className = "tool-card-body";
        const argsLabel = document.createElement("div");
        argsLabel.className = "tool-block-label";
        argsLabel.textContent = "Arguments";
        const argsPre = document.createElement("pre");
        const rawArgs = run.arguments !== undefined ? run.arguments : run.arguments_json;
        let argsText = renderArguments(rawArgs);
        if (typeof rawArgs === "string") {
          try {
            argsText = JSON.stringify(JSON.parse(rawArgs), null, 2);
          } catch (err) {
            /* 保留原始文本 */
          }
        }
        argsPre.textContent = argsText;
        const obsLabel = document.createElement("div");
        obsLabel.className = "tool-block-label";
        obsLabel.textContent = "Observation";
        const obsPre = document.createElement("pre");
        let obsText = renderArguments(result);
        if (obsText.length > 4000) {
          obsText = obsText.slice(0, 4000) + "\n… [truncated]";
        }
        obsPre.textContent = obsText;
        body.appendChild(argsLabel);
        body.appendChild(argsPre);
        body.appendChild(obsLabel);
        body.appendChild(obsPre);
        holder.appendChild(body);
        el.stream.appendChild(holder);
      });

      if (!(session.messages || []).length && !(session.tool_runs || []).length) {
        const hint = document.createElement("p");
        hint.className = "empty-hint";
        hint.textContent = "该会话暂无消息，发送一条指令开始分析。";
        el.stream.appendChild(hint);
      }

      await loadSessions();
      scrollToBottom(true);
    } catch (err) {
      showToast("会话加载失败：" + err.message, true);
    }
  }

  function startNewSession() {
    state.sessionId = null;
    el.chatTitle.textContent = "新会话";
    el.chatSubtitle.textContent = "选择左侧演示指令，或直接描述你的运维分析需求";
    el.stream.innerHTML =
      '<div class="welcome-card">' +
      "<h3>运维与安全日志分析助手</h3>" +
      "<p>我会先调用只读工具获取可验证的事实，再给出结论；不会编造指标或日志内容。</p>" +
      "<ul><li>支持 JSONL / CSV 告警统计与值班日报生成</li>" +
      "<li>支持系统健康巡检与允许目录内文件检索</li>" +
      "<li>所有工具只读，路径限制在白名单目录内</li></ul></div>";
    renderSessions([]);
    loadSessions();
    el.input.focus();
  }

  /* ---------- 聊天与 SSE ---------- */

  function setStreaming(value) {
    state.streaming = value;
    el.sendButton.disabled = value;
    el.sendButton.textContent = value ? "生成中…" : "发送";
    el.input.disabled = value;
  }

  async function sendMessage(text) {
    const message = (text || "").trim();
    if (!message || state.streaming) return;

    if (el.stream.querySelector(".welcome-card")) {
      el.stream.innerHTML = "";
    }

    appendUserMessage(message);
    el.input.value = "";
    autoResize();
    const ctx = appendAssistantMessage();
    setStreaming(true);

    state.abortController = new AbortController();
    let answer = "";

    try {
      const response = await fetch("/api/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: state.sessionId, message: message }),
        signal: state.abortController.signal,
      });

      if (!response.ok || !response.body) {
        const raw = await response.text();
        let detail = raw;
        try {
          detail = JSON.parse(raw).error || raw;
        } catch (err) {
          /* 保留原始文本 */
        }
        throw new Error(detail || "HTTP " + response.status);
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let buffer = "";

      while (true) {
        const chunk = await reader.read();
        if (chunk.done) break;
        buffer += decoder.decode(chunk.value, { stream: true });

        let boundary = buffer.indexOf("\n\n");
        while (boundary !== -1) {
          const frame = buffer.slice(0, boundary);
          buffer = buffer.slice(boundary + 2);
          const line = frame.split("\n").find(function (item) {
            return item.startsWith("data:");
          });
          if (line) {
            const payload = line.slice(5).trim();
            if (payload) {
              try {
                handleEvent(JSON.parse(payload), ctx);
              } catch (err) {
                console.error("SSE 解析失败", err, payload);
              }
            }
          }
          boundary = buffer.indexOf("\n\n");
        }
      }

      if (ctx.bubble.classList.contains("typing")) {
        finishAssistantMessage(ctx, answer || "（本次没有返回内容）");
      }
    } catch (err) {
      if (err.name === "AbortError") {
        finishAssistantMessage(ctx, answer || "（已中断）");
      } else {
        finishAssistantMessage(ctx, "**请求失败**：" + err.message);
        showToast("请求失败：" + err.message, true);
      }
    } finally {
      setStreaming(false);
      state.abortController = null;
      await loadSessions();
      scrollToBottom(false);
      el.input.focus();
    }

    function handleEvent(event, context) {
      switch (event.type) {
        case "session":
          if (event.session_id) {
            state.sessionId = event.session_id;
            loadSessions();
          }
          break;
        case "thought": {
          const thought = ensureThoughtBlock(context, event.step);
          thought.text += (thought.text ? "\n" : "") + (event.content || "");
          thought.body.textContent = thought.text;
          break;
        }
        case "tool_call":
          ensureToolCard(context, event);
          break;
        case "tool_result":
          updateToolCard(context, event);
          break;
        case "answer":
          answer = event.content || "";
          finishAssistantMessage(context, answer);
          break;
        case "done":
          if (event.session_id) {
            state.sessionId = event.session_id;
          }
          if (!answer && context.bubble.classList.contains("typing")) {
            finishAssistantMessage(context, "（本次没有返回内容）");
          }
          break;
        case "error":
          finishAssistantMessage(context, "**执行出错**：" + (event.message || "未知错误"));
          showToast(event.message || "执行出错", true);
          break;
        default:
          break;
      }
      scrollToBottom(false);
    }
  }

  /* ---------- 侧栏数据 ---------- */

  function applyLlmHealth(llm) {
    const info = llm || {};
    if (info.provider) {
      updateProviderTag(info.provider);
    }
    if (info.ok) {
      const models = Array.isArray(info.models) ? info.models : [];
      const name = models.length ? String(models[0]) : (info.model || "已连接");
      el.llmBadge.className = "badge badge-ok";
      el.llmText.textContent = name.length > 22 ? name.slice(0, 22) + "…" : name;
      el.llmBadge.title = info.note || ("模型列表：" + models.join(", "));
    } else {
      el.llmBadge.className = "badge badge-error";
      el.llmText.textContent = "未连接";
      el.llmBadge.title = info.error || "无法连接模型服务";
    }
  }

  function updateProviderTag(provider) {
    const isGateway = provider === "gateway";
    if (el.llmProviderTag) {
      el.llmProviderTag.textContent = isGateway ? "网关" : "本地";
      el.llmProviderTag.classList.toggle("gateway", isGateway);
    }
  }

  function setLlmMode(provider) {
    state.llmProvider = provider === "gateway" ? "gateway" : "local";
    const isGateway = state.llmProvider === "gateway";
    el.llmModeLocal.classList.toggle("active", !isGateway);
    el.llmModeGateway.classList.toggle("active", isGateway);
    el.llmBaseUrl.placeholder = isGateway
      ? "https://gateway.company.com/v1"
      : "http://127.0.0.1:8080/v1";
    updateKeyHint(state.llmConfig);
  }

  function updateKeyHint(config) {
    if (state.llmProvider === "local") {
      el.llmKeyHint.textContent = "本地模式可留空（默认使用 local 占位符）";
      return;
    }
    if (config && config.has_api_key) {
      el.llmKeyHint.textContent =
        "已配置：" + (config.api_key_masked || "***") + "（留空则保留现有 Key）";
    } else {
      el.llmKeyHint.textContent = "请输入公司网关或模型服务商提供的 API Key";
    }
  }

  async function loadHealth() {
    try {
      const data = await requestJSON("/api/health");
      applyLlmHealth((data && data.llm) || {});
    } catch (err) {
      el.llmBadge.className = "badge badge-error";
      el.llmText.textContent = "检测失败";
      el.llmBadge.title = err.message;
    }
  }

  async function loadLlmConfig() {
    try {
      const data = await requestJSON("/api/llm/config");
      const cfg = (data && data.config) || null;
      if (!cfg) return null;
      state.llmConfig = cfg;
      updateProviderTag(cfg.provider || "local");
      return cfg;
    } catch (err) {
      return null;
    }
  }

  async function openLlmModal() {
    const cfg = await loadLlmConfig();
    if (cfg) {
      setLlmMode(cfg.provider || "local");
      el.llmBaseUrl.value = cfg.base_url || "http://127.0.0.1:8080/v1";
      el.llmModel.value = cfg.model || "Qwen3.5-9B";
      el.llmTemperature.value = String(cfg.temperature != null ? cfg.temperature : 0.2);
      el.llmTimeout.value = String(cfg.timeout_seconds != null ? cfg.timeout_seconds : 120);
      el.llmApiKey.value = "";
      updateKeyHint(cfg);
    } else {
      setLlmMode("local");
    }
    el.llmModal.hidden = false;
  }

  function closeLlmModal() {
    el.llmModal.hidden = true;
    el.llmApiKey.value = "";
  }

  async function saveLlmConfig(event) {
    event.preventDefault();
    const payload = {
      provider: state.llmProvider,
      base_url: el.llmBaseUrl.value.trim(),
      model: el.llmModel.value.trim(),
      temperature: Number(el.llmTemperature.value),
      timeout_seconds: Number(el.llmTimeout.value),
    };
    const rawKey = el.llmApiKey.value.trim();
    if (rawKey) {
      payload.api_key = rawKey;
    }

    el.llmSave.disabled = true;
    el.llmSave.textContent = "检测中…";
    try {
      const data = await requestJSON("/api/llm/config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      state.llmConfig = data.config || null;
      updateProviderTag((data.config && data.config.provider) || state.llmProvider);
      applyLlmHealth(data.health || {});
      el.llmApiKey.value = "";
      updateKeyHint(state.llmConfig);
      if (data.health && data.health.ok) {
        showToast(data.health.note || "模型配置已生效并连接成功", false);
        closeLlmModal();
      } else {
        const msg = (data.health && data.health.error) || "配置已保存，但健康检查未通过";
        showToast(msg, true);
      }
    } catch (err) {
      showToast("保存失败：" + err.message, true);
    } finally {
      el.llmSave.disabled = false;
      el.llmSave.textContent = "保存并检测";
    }
  }

  function formatBytes(bytes) {
    if (!bytes || bytes < 1024) return (bytes || 0) + " B";
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + " KB";
    return (bytes / 1024 / 1024).toFixed(2) + " MB";
  }

  async function loadIngestFiles(renderModal) {
    try {
      const data = await requestJSON("/api/ingest/files");
      const files = (data && Array.isArray(data.files)) ? data.files : [];
      el.ingestCount.textContent = String(files.length);

      if (data && data.token_configured) {
        el.ingestTokenBadge.className = "badge badge-ok";
        el.ingestTokenText.textContent = "Token 已配置";
        el.ingestTokenTip.innerHTML =
          "鉴权已启用，支持 <code>Authorization: Bearer &lt;TOKEN&gt;</code> 或 <code>X-API-Key: &lt;TOKEN&gt;</code>。";
      } else {
        el.ingestTokenBadge.className = "badge badge-warn";
        el.ingestTokenText.textContent = "未配置 Token";
        el.ingestTokenTip.innerHTML =
          "当前未配置接入密钥：请设置环境变量 <code>OPS_AGENT_INGEST_TOKEN</code> 后重启服务以开启写入。";
      }

      if (renderModal !== false) {
        renderIngestFiles(files);
      }
    } catch (err) {
      el.ingestCount.textContent = "–";
      if (renderModal) {
        showToast("接入文件加载失败：" + err.message, true);
      }
    }
  }

  function renderIngestFiles(files) {
    el.ingestFilesList.innerHTML = "";
    if (!files.length) {
      const empty = document.createElement("p");
      empty.className = "empty-hint";
      empty.textContent = "暂无已接入文件，可使用下方 curl 示例推送一条测试告警。";
      el.ingestFilesList.appendChild(empty);
      return;
    }
    files.forEach(function (item) {
      const row = document.createElement("div");
      row.className = "ingest-file-row";

      const info = document.createElement("div");
      info.className = "ingest-file-info";
      const name = document.createElement("div");
      name.className = "ingest-file-name";
      name.textContent = item.file_path || item.name || "";
      const meta = document.createElement("div");
      meta.className = "ingest-file-meta";
      meta.textContent =
        (item.line_count != null ? item.line_count : 0) +
        " 条 · " +
        formatBytes(item.size_bytes) +
        " · " +
        formatTime(item.updated_at);
      info.appendChild(name);
      info.appendChild(meta);

      const analyzeBtn = document.createElement("button");
      analyzeBtn.type = "button";
      analyzeBtn.className = "secondary-button ingest-analyze-btn";
      analyzeBtn.textContent = "分析此文件";
      analyzeBtn.addEventListener("click", function () {
        const targetPath = item.file_path || item.name || "";
        el.input.value =
          "请分析 " +
          targetPath +
          " 中的 EDR 告警，重点排查违规外联和未闭环项，并生成值班日报。";
        closeIngestModal();
        autoResize();
        el.input.focus();
      });

      row.appendChild(info);
      row.appendChild(analyzeBtn);
      el.ingestFilesList.appendChild(row);
    });
  }

  async function openIngestModal() {
    el.ingestModal.hidden = false;
    await loadIngestFiles(true);
  }

  function closeIngestModal() {
    el.ingestModal.hidden = true;
  }

  async function copyCurlSample() {
    const text = el.ingestCurlSample.textContent || "";
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
      } else {
        const ta = document.createElement("textarea");
        ta.value = text;
        document.body.appendChild(ta);
        ta.select();
        document.execCommand("copy");
        ta.remove();
      }
      showToast("已复制 curl 推送命令（请替换 <YOUR_INGEST_TOKEN>）", false);
    } catch (err) {
      showToast("复制失败，请手动选中复制", true);
    }
  }

  async function loadTools() {
    try {
      const data = await requestJSON("/api/tools");
      state.tools = (data && data.tools) || [];
      el.toolsCount.textContent = String(state.tools.length);
    } catch (err) {
      el.toolsCount.textContent = "–";
      showToast("工具列表加载失败：" + err.message, true);
    }
  }

  function openToolsModal() {
    el.toolsBody.innerHTML = "";
    if (!state.tools.length) {
      const empty = document.createElement("p");
      empty.className = "empty-hint";
      empty.textContent = "暂无已注册工具";
      el.toolsBody.appendChild(empty);
    }
    state.tools.forEach(function (tool) {
      const card = document.createElement("section");
      card.className = "tool-spec";
      const title = document.createElement("h3");
      title.textContent = tool.name;
      const desc = document.createElement("p");
      desc.textContent = tool.description || "";
      const schema = document.createElement("pre");
      schema.textContent = JSON.stringify(tool.parameters || {}, null, 2);
      card.appendChild(title);
      card.appendChild(desc);
      card.appendChild(schema);
      el.toolsBody.appendChild(card);
    });
    el.toolsModal.hidden = false;
  }

  function closeToolsModal() {
    el.toolsModal.hidden = true;
  }

  /* ---------- 输入框 ---------- */

  function autoResize() {
    el.input.style.height = "auto";
    el.input.style.height = Math.min(el.input.scrollHeight, 180) + "px";
  }

  /* ---------- 事件绑定 ---------- */

  el.composer.addEventListener("submit", function (event) {
    event.preventDefault();
    sendMessage(el.input.value);
  });

  el.input.addEventListener("keydown", function (event) {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      sendMessage(el.input.value);
    }
  });

  el.input.addEventListener("input", autoResize);

  el.newSession.addEventListener("click", function () {
    startNewSession();
    el.sidebar.classList.remove("open");
  });

  document.querySelectorAll(".prompt-card").forEach(function (card) {
    card.addEventListener("click", function () {
      const prompt = card.getAttribute("data-prompt") || card.textContent || "";
      el.input.value = prompt;
      autoResize();
      el.input.focus();
      el.sidebar.classList.remove("open");
    });
  });

  el.toolsButton.addEventListener("click", openToolsModal);
  el.toolsClose.addEventListener("click", closeToolsModal);
  el.toolsModal.addEventListener("click", function (event) {
    if (event.target === el.toolsModal) closeToolsModal();
  });

  el.llmConfigButton.addEventListener("click", openLlmModal);
  el.llmClose.addEventListener("click", closeLlmModal);
  el.llmCancel.addEventListener("click", closeLlmModal);
  el.llmModal.addEventListener("click", function (event) {
    if (event.target === el.llmModal) closeLlmModal();
  });
  el.llmModeLocal.addEventListener("click", function () {
    setLlmMode("local");
  });
  el.llmModeGateway.addEventListener("click", function () {
    setLlmMode("gateway");
  });
  el.llmResetLocal.addEventListener("click", function () {
    setLlmMode("local");
    el.llmBaseUrl.value = "http://127.0.0.1:8080/v1";
    el.llmApiKey.value = "";
    el.llmModel.value = "Qwen3.5-9B";
    el.llmTemperature.value = "0.2";
    el.llmTimeout.value = "120";
  });
  el.llmForm.addEventListener("submit", saveLlmConfig);

  el.ingestButton.addEventListener("click", openIngestModal);
  el.ingestClose.addEventListener("click", closeIngestModal);
  el.ingestModal.addEventListener("click", function (event) {
    if (event.target === el.ingestModal) closeIngestModal();
  });
  el.ingestRefresh.addEventListener("click", function () {
    loadIngestFiles(true);
  });
  el.ingestCopyCurl.addEventListener("click", copyCurlSample);

  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape") {
      closeToolsModal();
      closeLlmModal();
      closeIngestModal();
    }
  });

  el.menuButton.addEventListener("click", function () {
    el.sidebar.classList.toggle("open");
  });

  /* ---------- 启动 ---------- */

  loadLlmConfig();
  loadHealth();
  loadTools();
  loadIngestFiles(false);
  loadSessions();
  setInterval(loadHealth, 30000);
  autoResize();
  el.input.focus();
})();
