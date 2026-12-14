const state = {
  followMode: "auto",
  activeConversationId: null,
  conversations: [],
  turns: [],
  steps: [],
  config: null,
  cacheCount: 0,
  displayMode: localStorage.getItem("tt_display_mode") || "zh", // "zh" | "bilingual"
  autoScroll: localStorage.getItem("tt_auto_scroll") !== "false",
  theme: localStorage.getItem("tt_theme") || "dark",
  expandedRaw: new Set(),
  expandedTool: new Map(), // stepKey -> toolIdx
};

const PRESETS = {
  deepseek: {
    base: "https://api.deepseek.com/v1",
    model: "deepseek-chat",
  },
  gemini: {
    base: "https://generativelanguage.googleapis.com/v1beta/openai",
    model: "gemini-2.5-flash",
  },
  siliconflow: {
    base: "https://api.siliconflow.cn/v1",
    model: "Qwen/Qwen2.5-7B-Instruct",
  },
  openai: {
    base: "https://api.openai.com/v1",
    model: "gpt-4o-mini",
  },
  ollama: {
    base: "http://127.0.0.1:11434/v1",
    model: "qwen2.5:7b",
  },
};

const el = {
  connectionBadge: document.getElementById("connectionBadge"),
  connectionLabel: document.getElementById("connectionLabel"),
  conversationSelect: document.getElementById("conversationSelect"),
  followToggleBtn: document.getElementById("followToggleBtn"),
  modeZhBtn: document.getElementById("modeZhBtn"),
  modeBilingualBtn: document.getElementById("modeBilingualBtn"),
  autoScrollBtn: document.getElementById("autoScrollBtn"),
  copyMarkdownBtn: document.getElementById("copyMarkdownBtn"),
  themeToggleBtn: document.getElementById("themeToggleBtn"),
  themeIcon: document.getElementById("themeIcon"),
  settingsBtn: document.getElementById("settingsBtn"),
  metaWatchPath: document.getElementById("metaWatchPath"),
  metaStats: document.getElementById("metaStats"),
  retryAllBtn: document.getElementById("retryAllBtn"),
  configNotice: document.getElementById("configNotice"),
  openSettingsFromBanner: document.getElementById("openSettingsFromBanner"),
  timeline: document.getElementById("timeline"),
  emptyState: document.getElementById("emptyState"),
  emptyTitle: document.getElementById("emptyTitle"),
  emptyDesc: document.getElementById("emptyDesc"),
  settingsModal: document.getElementById("settingsModal"),
  closeSettingsBtn: document.getElementById("closeSettingsBtn"),
  cancelSettingsBtn: document.getElementById("cancelSettingsBtn"),
  settingsForm: document.getElementById("settingsForm"),
  cfgApiBase: document.getElementById("cfgApiBase"),
  cfgApiKey: document.getElementById("cfgApiKey"),
  cfgApiKeyHint: document.getElementById("cfgApiKeyHint"),
  cfgModel: document.getElementById("cfgModel"),
  cfgConcurrency: document.getElementById("cfgConcurrency"),
  cfgTimeout: document.getElementById("cfgTimeout"),
  cfgSkipRatio: document.getElementById("cfgSkipRatio"),
  cfgBrainDir: document.getElementById("cfgBrainDir"),
  cfgHookInjectMode: document.getElementById("cfgHookInjectMode"),
  clearCacheBtn: document.getElementById("clearCacheBtn"),
  toastContainer: document.getElementById("toastContainer"),
};

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function renderInlineMarkdown(escaped) {
  let out = escaped.replace(/`([^`\n]+)`/g, "<code>$1</code>");
  out = out.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  return out;
}

function renderProse(text) {
  if (!text) return "";
  const normalized = String(text).replace(/\r\n/g, "\n").trim();
  if (!normalized) return "";

  const segments = normalized.split(/(```[\s\S]*?```)/g);
  const htmlParts = [];

  for (const seg of segments) {
    if (!seg) continue;
    if (seg.startsWith("```") && seg.endsWith("```")) {
      const inner = seg.slice(3, -3).replace(/^[a-zA-Z0-9_-]+\n/, "");
      htmlParts.push(`<pre><code>${escapeHtml(inner.trim())}</code></pre>`);
      continue;
    }

    const paragraphs = seg.split(/\n{2,}/);
    for (const para of paragraphs) {
      const trimmed = para.trim();
      if (!trimmed) continue;
      const lines = trimmed
        .split("\n")
        .map((ln) => renderInlineMarkdown(escapeHtml(ln)))
        .join("<br />");
      htmlParts.push(`<p>${lines}</p>`);
    }
  }
  return htmlParts.join("");
}

function formatLocalTime(isoStr, includeDate = false) {
  if (!isoStr) return "--:--:--";
  const date = new Date(isoStr);
  if (Number.isNaN(date.getTime())) return isoStr;
  if (includeDate) {
    return date.toLocaleString("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    });
  }
  return date.toLocaleTimeString("zh-CN", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

function showToast(message) {
  const div = document.createElement("div");
  div.className = "toast";
  div.textContent = message;
  el.toastContainer.appendChild(div);
  setTimeout(() => {
    div.remove();
  }, 2600);
}

function applyTheme(theme) {
  state.theme = theme === "light" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", state.theme);
  localStorage.setItem("tt_theme", state.theme);
  el.themeIcon.textContent = state.theme === "dark" ? "☀" : "☾";
}

function applyControlsUI() {
  el.followToggleBtn.classList.toggle("active", state.followMode === "auto");
  el.modeZhBtn.classList.toggle("active", state.displayMode === "zh");
  el.modeBilingualBtn.classList.toggle("active", state.displayMode === "bilingual");
  el.autoScrollBtn.classList.toggle("active", state.autoScroll);
}

function setConnectionState(connState, label) {
  el.connectionBadge.setAttribute("data-state", connState);
  el.connectionLabel.textContent = label;
}

function renderConversationsDropdown() {
  const select = el.conversationSelect;
  select.innerHTML = "";
  if (!state.conversations.length) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.textContent = "暂无会话日志";
    select.appendChild(opt);
    select.disabled = true;
    return;
  }

  select.disabled = false;
  for (const conv of state.conversations) {
    const opt = document.createElement("option");
    opt.value = conv.conversation_id;
    const countLabel = conv.step_count > 0 ? ` (${conv.step_count}步)` : " (空)";
    opt.textContent = `${conv.title}${countLabel}`;
    if (conv.conversation_id === state.activeConversationId) {
      opt.selected = true;
    }
    select.appendChild(opt);
  }
}

function renderStatusStrip() {
  const watchDir = state.config?.resolved_brain_dir || "~/.gemini/antigravity/brain";
  el.metaWatchPath.textContent = `监听：${watchDir}`;
  el.metaWatchPath.title = watchDir;

  const failedCount = state.steps.filter((s) => s.translation_status === "failed").length;
  el.metaStats.textContent = `${state.steps.length} 步思考 · 本地缓存 ${state.cacheCount} 条`;
  el.retryAllBtn.classList.toggle("hidden", failedCount === 0);

  const showNotice = state.config && !state.config.credentials_ready;
  el.configNotice.classList.toggle("hidden", !showNotice);
}

function getStatusBadgeInfo(step) {
  switch (step.translation_status) {
    case "done":
      return { text: step.cached ? "已完成 · 缓存" : "已完成", cls: "done" };
    case "translating":
      return { text: "翻译中...", cls: "translating" };
    case "skipped":
      return { text: "已跳过（中文）", cls: "skipped" };
    case "failed":
      return { text: "翻译失败", cls: "failed" };
    default:
      return { text: "等待中", cls: "pending" };
  }
}

function renderThoughtCard(step) {
  const stepKey = `${step.conversation_id}:${step.step_index}`;
  const isRawExpanded = state.expandedRaw.has(stepKey);
  const badge = getStatusBadgeInfo(step);
  const localTime = formatLocalTime(step.created_at);

  const card = document.createElement("article");
  card.className = "thought-card";
  card.dataset.stepIndex = String(step.step_index);

  // Header
  const header = document.createElement("div");
  header.className = "card-header";

  const metaLeft = document.createElement("div");
  metaLeft.className = "card-meta-left";
  metaLeft.innerHTML = `
    <span class="step-badge">Step #${step.step_index}</span>
    <span class="time-badge" title="${escapeHtml(step.created_at || "")}">${escapeHtml(localTime)}</span>
    ${step.model ? `<span class="model-badge">${escapeHtml(step.model)}</span>` : ""}
    <span class="status-badge" data-status="${badge.cls}">${escapeHtml(badge.text)}</span>
  `;

  const actions = document.createElement("div");
  actions.className = "card-actions";

  if (state.displayMode === "zh") {
    const rawBtn = document.createElement("button");
    rawBtn.type = "button";
    rawBtn.className = "btn btn-xs";
    rawBtn.textContent = isRawExpanded ? "收起原文" : "查看原文";
    rawBtn.addEventListener("click", () => {
      if (state.expandedRaw.has(stepKey)) {
        state.expandedRaw.delete(stepKey);
      } else {
        state.expandedRaw.add(stepKey);
      }
      renderTimeline(false);
    });
    actions.appendChild(rawBtn);
  }

  if (step.translation_status === "failed") {
    const retryBtn = document.createElement("button");
    retryBtn.type = "button";
    retryBtn.className = "btn btn-xs btn-danger-ghost";
    retryBtn.textContent = "[翻译失败，点击重试]";
    retryBtn.title = step.translation_error || "点击重试翻译";
    retryBtn.addEventListener("click", () => retryStep(step.conversation_id, step.step_index, false));
    actions.appendChild(retryBtn);
  } else if (step.translation_status === "done") {
    const retranslateBtn = document.createElement("button");
    retranslateBtn.type = "button";
    retranslateBtn.className = "btn btn-xs";
    retranslateBtn.textContent = "重译";
    retranslateBtn.title = "忽略缓存重新翻译此步";
    retranslateBtn.addEventListener("click", () => retryStep(step.conversation_id, step.step_index, true));
    actions.appendChild(retranslateBtn);
  }

  header.appendChild(metaLeft);
  header.appendChild(actions);
  card.appendChild(header);

  // Body
  const body = document.createElement("div");
  body.className = "card-body";

  const renderZhSide = () => {
    const wrap = document.createElement("div");
    if (step.translation_status === "translating" || step.translation_status === "pending") {
      wrap.innerHTML = `
        <div class="translating-placeholder">
          <span class="spinner"></span>
          <span>正在调用轻量翻译模型生成中文概述...</span>
        </div>
        <div class="prose english-prose">${renderProse(step.thinking)}</div>
      `;
    } else if (step.translation_status === "failed") {
      const errBox = document.createElement("div");
      errBox.className = "error-box";
      const errMsg = document.createElement("span");
      errMsg.textContent = `翻译失败：${step.translation_error || "未知错误"}（已展示英文原文）`;
      const inlineRetry = document.createElement("button");
      inlineRetry.type = "button";
      inlineRetry.className = "btn btn-xs btn-danger-ghost";
      inlineRetry.textContent = "[点击重试]";
      inlineRetry.addEventListener("click", () => retryStep(step.conversation_id, step.step_index, false));
      errBox.appendChild(errMsg);
      errBox.appendChild(inlineRetry);
      wrap.appendChild(errBox);

      const enFallback = document.createElement("div");
      enFallback.className = "prose english-prose";
      enFallback.innerHTML = renderProse(step.thinking);
      wrap.appendChild(enFallback);
    } else {
      const zhDiv = document.createElement("div");
      zhDiv.className = "prose";
      zhDiv.innerHTML = renderProse(step.translated_text || step.thinking);
      wrap.appendChild(zhDiv);
    }
    return wrap;
  };

  if (state.displayMode === "bilingual") {
    const grid = document.createElement("div");
    grid.className = "bilingual-grid";

    const zhCol = document.createElement("div");
    zhCol.className = "pane-col";
    zhCol.innerHTML = `<div class="pane-label">简体中文</div>`;
    zhCol.appendChild(renderZhSide());

    const enCol = document.createElement("div");
    enCol.className = "pane-col";
    enCol.innerHTML = `<div class="pane-label">English Original</div><div class="prose english-prose">${renderProse(step.thinking)}</div>`;

    grid.appendChild(zhCol);
    grid.appendChild(enCol);
    body.appendChild(grid);
  } else {
    body.appendChild(renderZhSide());
    if (isRawExpanded) {
      const rawBox = document.createElement("div");
      rawBox.className = "raw-collapsible";
      rawBox.innerHTML = `
        <div class="pane-label">English Original</div>
        <div class="prose english-prose">${renderProse(step.thinking)}</div>
      `;
      body.appendChild(rawBox);
    }
  }

  card.appendChild(body);

  // Tool Calls Footer
  if (Array.isArray(step.tool_calls) && step.tool_calls.length > 0) {
    const footer = document.createElement("div");
    footer.className = "card-footer";

    const pills = document.createElement("div");
    pills.className = "tool-pills";
    const activeToolIdx = state.expandedTool.get(stepKey);

    step.tool_calls.forEach((tc, idx) => {
      const pill = document.createElement("button");
      pill.type = "button";
      pill.className = `tool-pill ${activeToolIdx === idx ? "active" : ""}`;
      pill.textContent = tc.label || `${tc.name}()`;
      pill.title = "点击查看或收起完整工具参数";
      pill.addEventListener("click", () => {
        if (state.expandedTool.get(stepKey) === idx) {
          state.expandedTool.delete(stepKey);
        } else {
          state.expandedTool.set(stepKey, idx);
        }
        renderTimeline(false);
      });
      pills.appendChild(pill);
    });

    footer.appendChild(pills);

    if (activeToolIdx !== undefined && step.tool_calls[activeToolIdx]) {
      const drawer = document.createElement("pre");
      drawer.className = "tool-args-drawer";
      drawer.textContent = JSON.stringify(step.tool_calls[activeToolIdx].args || {}, null, 2);
      footer.appendChild(drawer);
    }

    card.appendChild(footer);
  }

  return card;
}

function renderTimeline(shouldAutoScroll = false) {
  const timeline = el.timeline;
  timeline.innerHTML = "";

  if (!state.activeConversationId || !state.steps.length) {
    el.emptyState.classList.remove("hidden");
    if (state.activeConversationId) {
      el.emptyTitle.textContent = "当前会话暂无思考概述记录";
      el.emptyDesc.textContent = "当模型产生包含 thinking 字段的推理步骤时，将自动出现在这里。";
    } else {
      el.emptyTitle.textContent = "等待 Antigravity 会话日志";
      el.emptyDesc.innerHTML =
        "正在只读监听目录中的 <code>.system_generated/logs/transcript.jsonl</code>。当模型生成思考概述（Thought Summary）时，将在此实时显示。";
    }
    return;
  }

  el.emptyState.classList.add("hidden");

  // Group steps by turn_id preserving turn order
  const stepsByTurn = new Map();
  for (const step of state.steps) {
    const tid = step.turn_id || "turn-0";
    if (!stepsByTurn.has(tid)) stepsByTurn.set(tid, []);
    stepsByTurn.get(tid).push(step);
  }

  const turnsToRender = [...state.turns];
  for (const tid of stepsByTurn.keys()) {
    if (!turnsToRender.some((t) => t.turn_id === tid)) {
      turnsToRender.push({
        turn_id: tid,
        prompt_summary: "思考记录",
        created_at: stepsByTurn.get(tid)[0]?.created_at || "",
      });
    }
  }

  for (const turn of turnsToRender) {
    const turnSteps = stepsByTurn.get(turn.turn_id) || [];
    if (!turnSteps.length) continue;

    const group = document.createElement("section");
    group.className = "turn-group";

    const header = document.createElement("div");
    header.className = "turn-header";
    header.innerHTML = `
      <div class="turn-prompt-wrap">
        <span class="turn-tag">USER</span>
        <p class="turn-prompt">${escapeHtml(turn.prompt_summary || "用户提问")}</p>
      </div>
      <span class="turn-meta">${escapeHtml(formatLocalTime(turn.created_at, true))} · ${turnSteps.length} 步</span>
    `;
    group.appendChild(header);

    const stepsWrap = document.createElement("div");
    stepsWrap.className = "turn-steps";
    for (const step of turnSteps) {
      stepsWrap.appendChild(renderThoughtCard(step));
    }
    group.appendChild(stepsWrap);

    timeline.appendChild(group);
  }

  if (shouldAutoScroll && state.autoScroll) {
    window.scrollTo({
      top: document.documentElement.scrollHeight,
      behavior: "smooth",
    });
  }
}

function renderAll(shouldAutoScroll = false) {
  applyControlsUI();
  renderConversationsDropdown();
  renderStatusStrip();
  renderTimeline(shouldAutoScroll);
}

function applySnapshot(snapshot) {
  state.turns = Array.isArray(snapshot?.turns) ? snapshot.turns : [];
  state.steps = Array.isArray(snapshot?.steps) ? snapshot.steps : [];
}

function upsertStep(step) {
  if (!step || step.conversation_id !== state.activeConversationId) return false;
  const idx = state.steps.findIndex((s) => s.step_index === step.step_index);
  if (idx >= 0) {
    state.steps[idx] = step;
    return false;
  }
  state.steps.push(step);
  state.steps.sort((a, b) => a.step_index - b.step_index);
  return true;
}

function upsertTurn(turn, conversationId) {
  if (!turn || conversationId !== state.activeConversationId) return;
  if (!state.turns.some((t) => t.turn_id === turn.turn_id)) {
    state.turns.push(turn);
  }
}

function applyFullState(data) {
  state.followMode = data.follow_mode || "auto";
  state.activeConversationId = data.active_conversation_id || null;
  if (Array.isArray(data.conversations)) state.conversations = data.conversations;
  if (data.config) state.config = data.config;
  if (typeof data.cache_count === "number") state.cacheCount = data.cache_count;
  applySnapshot(data.snapshot);
}

async function bootstrapInitialState() {
  try {
    const resp = await fetch("/api/state");
    if (!resp.ok) return;
    const data = await resp.json();
    applyFullState(data);
    renderAll(false);
  } catch {
    // SSE init will retry
  }
}

async function fetchConversationSnapshot(mode, conversationId = null) {
  const resp = await fetch("/api/conversations/select", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ mode, conversation_id: conversationId }),
  });
  if (!resp.ok) {
    showToast("切换会话失败");
    return;
  }
  const data = await resp.json();
  applyFullState(data);
  renderAll(false);
}

async function retryStep(conversationId, stepIndex, force = false) {
  const resp = await fetch("/api/retry", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      conversation_id: conversationId,
      step_index: stepIndex,
      force,
    }),
  });
  if (!resp.ok) {
    showToast("触发重试失败");
  }
}

async function retryAllFailed() {
  if (!state.activeConversationId) return;
  const resp = await fetch("/api/retry", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      conversation_id: state.activeConversationId,
      retry_all: true,
    }),
  });
  if (resp.ok) {
    const data = await resp.json();
    showToast(`已重新排队 ${data.retried || 0} 条思考记录`);
  }
}

function buildMarkdownExport() {
  const activeConv = state.conversations.find((c) => c.conversation_id === state.activeConversationId);
  const title = activeConv?.title || state.activeConversationId || "Antigravity Thought Timeline";
  const lines = [`# ${title}`, ""];

  const stepsByTurn = new Map();
  for (const s of state.steps) {
    const tid = s.turn_id || "turn-0";
    if (!stepsByTurn.has(tid)) stepsByTurn.set(tid, []);
    stepsByTurn.get(tid).push(s);
  }

  for (const turn of state.turns) {
    const turnSteps = stepsByTurn.get(turn.turn_id) || [];
    if (!turnSteps.length) continue;
    lines.push(`## 用户提问：${turn.prompt_summary || "对话轮次"} (${formatLocalTime(turn.created_at, true)})`, "");
    for (const s of turnSteps) {
      const zh = (s.translated_text || s.thinking || "").trim();
      lines.push(`### Step #${s.step_index} · ${formatLocalTime(s.created_at)} · \`${s.model || "model"}\``, "");
      lines.push(zh, "");
      if (Array.isArray(s.tool_calls) && s.tool_calls.length) {
        const toolsStr = s.tool_calls.map((tc) => `\`${tc.label || tc.name}\``).join("、");
        lines.push(`> 工具调用：${toolsStr}`, "");
      }
    }
  }
  return lines.join("\n").trim() + "\n";
}

async function copyMarkdown() {
  if (!state.steps.length) {
    showToast("当前没有可导出的思考记录");
    return;
  }
  const md = buildMarkdownExport();
  try {
    await navigator.clipboard.writeText(md);
    showToast("已复制中文思维脉络 Markdown");
  } catch {
    const ta = document.createElement("textarea");
    ta.value = md;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
    showToast("已复制中文思维脉络 Markdown");
  }
}

function openSettingsModal() {
  const cfg = state.config || {};
  el.cfgApiBase.value = cfg.translate_api_base || "https://api.openai.com/v1";
  el.cfgApiKey.value = "";
  el.cfgApiKeyHint.textContent = cfg.has_api_key
    ? `当前已保存密钥：${cfg.translate_api_key_masked}（留空则保持不变）`
    : "当前未配置密钥（使用本地 Ollama 时可留空）";
  el.cfgModel.value = cfg.translate_model || "gpt-4o-mini";
  el.cfgConcurrency.value = cfg.concurrency ?? 3;
  el.cfgTimeout.value = cfg.translate_timeout ?? 15;
  el.cfgSkipRatio.value = cfg.chinese_skip_ratio ?? 0.4;
  el.cfgBrainDir.value = cfg.brain_dir || "";
  el.cfgHookInjectMode.value = cfg.hook_inject_mode || "error_message";
  el.settingsModal.classList.remove("hidden");
}

function closeSettingsModal() {
  el.settingsModal.classList.add("hidden");
}

async function saveSettings(event) {
  event.preventDefault();
  const payload = {
    translate_api_base: el.cfgApiBase.value.trim(),
    translate_model: el.cfgModel.value.trim(),
    concurrency: Number(el.cfgConcurrency.value),
    translate_timeout: Number(el.cfgTimeout.value),
    chinese_skip_ratio: Number(el.cfgSkipRatio.value),
    brain_dir: el.cfgBrainDir.value.trim(),
    hook_inject_mode: el.cfgHookInjectMode.value,
  };
  const keyInput = el.cfgApiKey.value.trim();
  if (keyInput) {
    payload.translate_api_key = keyInput;
  }

  const resp = await fetch("/api/settings", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!resp.ok) {
    showToast("保存设置失败");
    return;
  }
  state.config = await resp.json();
  closeSettingsModal();
  renderAll(false);
  showToast("设置已保存并立即生效");
}

function connectSSE() {
  setConnectionState("connecting", "连接中...");
  const source = new EventSource("/api/events");

  source.addEventListener("open", () => {
    setConnectionState("connected", "实时监听中");
  });

  source.addEventListener("error", () => {
    setConnectionState("disconnected", "重连中...");
  });

  source.addEventListener("init", (e) => {
    const data = JSON.parse(e.data);
    applyFullState(data);
    setConnectionState("connected", "实时监听中");
    renderAll(false);
  });

  source.addEventListener("conversations_updated", (e) => {
    const data = JSON.parse(e.data);
    state.conversations = data.conversations || [];
    renderConversationsDropdown();
  });

  source.addEventListener("active_conversation_changed", async (e) => {
    const data = JSON.parse(e.data);
    state.followMode = data.follow_mode || state.followMode;
    if (data.conversation_id !== state.activeConversationId) {
      await fetchConversationSnapshot(state.followMode, data.conversation_id);
    } else {
      applyControlsUI();
    }
  });

  source.addEventListener("turn_added", (e) => {
    const data = JSON.parse(e.data);
    upsertTurn(data.turn, data.conversation_id);
  });

  source.addEventListener("thought_added", (e) => {
    const data = JSON.parse(e.data);
    if (typeof data.cache_count === "number") state.cacheCount = data.cache_count;
    const isNew = upsertStep(data.step);
    if (data.conversation_id === state.activeConversationId) {
      renderStatusStrip();
      renderTimeline(isNew);
    }
  });

  source.addEventListener("thought_updated", (e) => {
    const data = JSON.parse(e.data);
    if (typeof data.cache_count === "number") state.cacheCount = data.cache_count;
    const isNew = upsertStep(data.step);
    if (data.conversation_id === state.activeConversationId) {
      renderStatusStrip();
      renderTimeline(isNew);
    }
  });

  source.addEventListener("settings_updated", (e) => {
    const data = JSON.parse(e.data);
    state.config = data.config;
    renderStatusStrip();
  });
}

function bindEvents() {
  el.conversationSelect.addEventListener("change", (e) => {
    const cid = e.target.value;
    if (!cid) return;
    fetchConversationSnapshot("manual", cid);
  });

  el.followToggleBtn.addEventListener("click", () => {
    const nextMode = state.followMode === "auto" ? "manual" : "auto";
    fetchConversationSnapshot(nextMode, state.activeConversationId);
  });

  el.modeZhBtn.addEventListener("click", () => {
    state.displayMode = "zh";
    localStorage.setItem("tt_display_mode", "zh");
    renderAll(false);
  });

  el.modeBilingualBtn.addEventListener("click", () => {
    state.displayMode = "bilingual";
    localStorage.setItem("tt_display_mode", "bilingual");
    renderAll(false);
  });

  el.autoScrollBtn.addEventListener("click", () => {
    state.autoScroll = !state.autoScroll;
    localStorage.setItem("tt_auto_scroll", String(state.autoScroll));
    applyControlsUI();
  });

  el.copyMarkdownBtn.addEventListener("click", copyMarkdown);
  el.themeToggleBtn.addEventListener("click", () => applyTheme(state.theme === "dark" ? "light" : "dark"));
  el.settingsBtn.addEventListener("click", openSettingsModal);
  el.openSettingsFromBanner.addEventListener("click", openSettingsModal);
  el.closeSettingsBtn.addEventListener("click", closeSettingsModal);
  el.cancelSettingsBtn.addEventListener("click", closeSettingsModal);
  el.settingsForm.addEventListener("submit", saveSettings);
  el.retryAllBtn.addEventListener("click", retryAllFailed);

  el.clearCacheBtn.addEventListener("click", async () => {
    const resp = await fetch("/api/cache/clear", { method: "POST" });
    if (resp.ok) {
      state.cacheCount = 0;
      renderStatusStrip();
      showToast("本地翻译缓存已清空");
    }
  });

  el.settingsModal.addEventListener("click", (e) => {
    if (e.target === el.settingsModal) closeSettingsModal();
  });

  document.querySelectorAll(".preset-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      const preset = PRESETS[btn.dataset.preset];
      if (!preset) return;
      el.cfgApiBase.value = preset.base;
      el.cfgModel.value = preset.model;
    });
  });
}

applyTheme(state.theme);
applyControlsUI();
bindEvents();
bootstrapInitialState();
connectSSE();
