/* OpsAgent 前端逻辑：会话管理、SSE 流式渲染、Markdown 与工具卡片。 */
(function () {
  "use strict";

  const state = {
    sessionId: null,
    streaming: false,
    tools: [],
    abortController: null,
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

  async function loadHealth() {
    try {
      const data = await requestJSON("/api/health");
      const llm = (data && data.llm) || {};
      if (llm.ok) {
        const models = Array.isArray(llm.models) ? llm.models : [];
        const name = models.length ? String(models[0]) : "已连接";
        el.llmBadge.className = "badge badge-ok";
        el.llmText.textContent = name.length > 22 ? name.slice(0, 22) + "…" : name;
        el.llmBadge.title = "模型列表：" + models.join(", ");
      } else {
        el.llmBadge.className = "badge badge-error";
        el.llmText.textContent = "未连接";
        el.llmBadge.title = llm.error || "无法连接本地 LLM 服务";
      }
    } catch (err) {
      el.llmBadge.className = "badge badge-error";
      el.llmText.textContent = "检测失败";
      el.llmBadge.title = err.message;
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
  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape") closeToolsModal();
  });

  el.menuButton.addEventListener("click", function () {
    el.sidebar.classList.toggle("open");
  });

  /* ---------- 启动 ---------- */

  loadHealth();
  loadTools();
  loadSessions();
  setInterval(loadHealth, 30000);
  autoResize();
  el.input.focus();
})();
