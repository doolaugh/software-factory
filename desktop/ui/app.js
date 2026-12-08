(() => {
  "use strict";

  // ---------------------------------------------------------------- state
  const S = {
    sessions: [],          // session views from the backend, newest first
    mode: "tasks",         // "tasks" (one agent you steer) or "factory" (agents working a backlog)
    current: null,         // selected session name, or null for "New task"
    detail: {},            // name -> { events, run, seq, diff, diffError, diffLoading, diffStale, runs }
    tab: "conversation",
    search: "",
    openTools: new Set(),  // keys of expanded tool cards, survives re-renders
    settings: { arn: "", region: "us-west-2" },
    pvView: { viewport: "desktop", full: false }, // Preview tab controls, shared across sessions
  };

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
  const esc = (s) => String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  const api = () => window.pywebview.api;

  const ICONS = {
    terminal: '<svg viewBox="0 0 16 16"><path d="m3.5 5 3 3-3 3M8.5 11.5h4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    file: '<svg viewBox="0 0 16 16"><path d="M4 1.75h5.25L12.5 5v9.25H4z" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/><path d="M9 1.75V5.3h3.5" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/></svg>',
    pencil: '<svg viewBox="0 0 16 16"><path d="M10.5 2.5 13.5 5.5 5.5 13.5H2.5v-3z" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/></svg>',
    folder: '<svg viewBox="0 0 16 16"><path d="M1.75 4h4.5l1.5 1.5h6.5v7.75H1.75z" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/></svg>',
    pr: '<svg viewBox="0 0 16 16"><circle cx="4" cy="3.5" r="1.6" fill="none" stroke="currentColor" stroke-width="1.5"/><circle cx="4" cy="12.5" r="1.6" fill="none" stroke="currentColor" stroke-width="1.5"/><circle cx="12" cy="12.5" r="1.6" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M4 5.1v5.8M12 10.9V6.5a2 2 0 0 0-2-2H7.5" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>',
    tool: '<svg viewBox="0 0 16 16"><circle cx="8" cy="8" r="5" fill="none" stroke="currentColor" stroke-width="1.5"/></svg>',
    check: '<svg viewBox="0 0 16 16"><path d="m3.5 8.5 3 3 6-7" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    x: '<svg viewBox="0 0 16 16"><path d="m4.5 4.5 7 7m0-7-7 7" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>',
    chev: '<svg class="chev" viewBox="0 0 16 16"><path d="m6 3.5 4.5 4.5L6 12.5" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    alert: '<svg viewBox="0 0 16 16"><circle cx="8" cy="8" r="6.25" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M8 4.75v3.75M8 11h.01" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/></svg>',
    info: '<svg viewBox="0 0 16 16"><circle cx="8" cy="8" r="6.25" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M8 7.25V11M8 5h.01" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/></svg>',
    diff: '<svg viewBox="0 0 16 16"><path d="M4 1.75h5.25L12.5 5v9.25H4z" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/><path d="M6.5 7h3M8 5.5v3M6.5 11h3" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/></svg>',
    camera: '<svg viewBox="0 0 16 16"><path d="M2 5.5A1.5 1.5 0 0 1 3.5 4h1.6l1-1.5h3.8l1 1.5h1.6A1.5 1.5 0 0 1 14 5.5v6A1.5 1.5 0 0 1 12.5 13h-9A1.5 1.5 0 0 1 2 11.5z" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/><circle cx="8" cy="8.5" r="2.3" fill="none" stroke="currentColor" stroke-width="1.4"/></svg>',
    globe: '<svg viewBox="0 0 16 16"><circle cx="8" cy="8" r="6.25" fill="none" stroke="currentColor" stroke-width="1.4"/><path d="M1.75 8h12.5M8 1.75c-2.2 2.4-2.2 10.1 0 12.5M8 1.75c2.2 2.4 2.2 10.1 0 12.5" fill="none" stroke="currentColor" stroke-width="1.3"/></svg>',
    moon: '<svg viewBox="0 0 16 16"><path d="M13 9.5A5.5 5.5 0 0 1 6.5 3 5.5 5.5 0 1 0 13 9.5z" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/></svg>',
    copy: '<svg viewBox="0 0 16 16"><rect x="5.75" y="5.75" width="8.5" height="8.5" rx="1.75" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M3.5 10.25h-.25a1.5 1.5 0 0 1-1.5-1.5v-5.5a1.5 1.5 0 0 1 1.5-1.5h5.5a1.5 1.5 0 0 1 1.5 1.5v.25" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>',
  };

  const TOOLS = {
    shell: { label: "Ran", icon: "terminal", summary: (i) => i.command },
    read_file: { label: "Read", icon: "file", summary: (i) => i.path },
    write_file: {
      label: "Wrote", icon: "pencil",
      summary: (i) => `${i.path ?? ""}${typeof i.content === "string" ? `  (${i.content.split("\n").length} lines)` : ""}`,
    },
    list_dir: { label: "Listed", icon: "folder", summary: (i) => i.path || "." },
    open_pull_request: { label: "Opened PR", icon: "pr", summary: (i) => i.title },
    start_preview_server: { label: "Started app", icon: "globe", summary: (i) => `${i.command ?? ""}  (port ${i.port ?? "?"})` },
    screenshot_preview: { label: "Screenshot", icon: "camera", summary: (i) => `${i.path || "/"} · ${i.viewport || "desktop"}${i.full_page ? " · full page" : ""}` },
    stop_preview_server: { label: "Stopped app", icon: "globe", summary: () => "" },
  };

  // ---------------------------------------------------------------- utils
  function timeAgo(ts) {
    if (!ts) return "";
    const s = Math.max(0, Date.now() / 1000 - ts);
    if (s < 45) return "now";
    if (s < 3600) return `${Math.round(s / 60)}m`;
    if (s < 86400) return `${Math.round(s / 3600)}h`;
    if (s < 604800) return `${Math.round(s / 86400)}d`;
    return new Date(ts * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric" });
  }
  const firstLine = (t) => (t || "").split("\n")[0].trim();
  const repoShort = (url) => (url || "").replace(/^https:\/\/github\.com\//, "").replace(/\.git$/, "");
  const statusLabel = { running: "Working", idle: "Ready", ended: "Ended", unknown: "Unknown" };
  const fmtNum = (n) => Number(n || 0).toLocaleString();

  function toast(message, kind = "info") {
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.innerHTML = `${kind === "error" ? ICONS.alert : kind === "success" ? ICONS.check : ICONS.info}<div>${esc(message)}</div>`;
    $("#toasts").append(el);
    setTimeout(() => { el.style.transition = "opacity .2s"; el.style.opacity = "0"; setTimeout(() => el.remove(), 220); }, kind === "error" ? 6000 : 3200);
  }

  function errMsg(e) {
    const m = (e && (e.message || e.toString())) || "Something went wrong";
    return m.replace(/^(ValueError|RuntimeError|KeyError|Exception):\s*/, "").replace(/^'(.*)'$/, "$1");
  }

  async function call(fn, ...args) {
    try {
      return await api()[fn](...args);
    } catch (e) {
      toast(errMsg(e), "error");
      throw e;
    }
  }

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      const ta = document.createElement("textarea");
      ta.value = text; document.body.append(ta); ta.select(); document.execCommand("copy"); ta.remove();
    }
  }

  const session = (name = S.current) => S.sessions.find((s) => s.name === name);

  // ---------------------------------------------------------------- sidebar
  function renderSidebar() {
    const q = S.search.toLowerCase();
    const list = S.sessions.filter((s) => !q || s.task.toLowerCase().includes(q) || s.repo.toLowerCase().includes(q));
    const active = list.filter((s) => s.status === "running" || s.status === "idle");
    const ended = list.filter((s) => s.status === "ended" || s.status === "unknown");
    const item = (s) => `
      <button class="session-item${s.name === S.current ? " active" : ""}" data-name="${esc(s.name)}" title="${esc(s.task)}">
        <span class="dot ${s.status}"></span>
        <span class="title">${esc(firstLine(s.task))}</span>
        <span class="time">${s.status === "running" ? "" : timeAgo(s.last_active)}</span>
        <span class="sub">${esc(repoShort(s.repo))}${s.pr_url ? ' · <span class="pr">PR open</span>' : ""}</span>
      </button>`;
    let html = "";
    if (active.length) html += `<div class="group-label">Active</div>${active.map(item).join("")}`;
    if (ended.length) html += `<div class="group-label">Earlier</div>${ended.map(item).join("")}`;
    if (!list.length) html = `<div class="empty-list">${q ? "No matching tasks" : "No tasks yet.<br>Start one to see it here."}</div>`;
    $("#session-list").innerHTML = html;
  }

  async function refreshSessions() {
    S.sessions = await api().list_sessions();
    renderSidebar();
    if (S.current) renderHeader();
    const repos = await api().recent_repos();
    $("#recent-repos").innerHTML = repos.map((r) => `<option value="${esc(r)}">`).join("");
  }

  // ---------------------------------------------------------------- world
  // The illustrated scene (and page palette) mirrors where you are and what the agent is doing.
  const world = window.World || null;
  const STATUS_WORLD = { running: "workshop", idle: "garden", ended: "night" };

  function syncWorld() {
    if (!world) return;
    if (S.mode === "factory") { world.set("factory"); return; }
    const s = session();
    if (!S.current || !s) world.set("desk");
    else if (S.tab === "terminal") world.set("lab");
    else if (S.tab === "changes") world.set("review");
    else if (S.tab === "preview") world.set("studio");
    else world.set(STATUS_WORLD[s.status] || "desk");
  }

  // Where new conversation content appears, for effects that come from the agent.
  function convoAnchor() {
    const el = $("#conversation");
    const r = el.getBoundingClientRect();
    return [r.left + r.width / 2 + (Math.random() - 0.5) * 240, r.bottom - 60];
  }

  function greeting() {
    const h = new Date().getHours();
    return h < 5 ? "Burning the midnight oil" : h < 12 ? "Good morning" : h < 18 ? "Good afternoon" : "Good evening";
  }

  // ---------------------------------------------------------------- views
  // The sidebar switch: Tasks (this file) or Factory (factory.js).
  function showMode(mode) {
    S.mode = mode;
    $$("#mode-seg [data-view]").forEach((b) => b.setAttribute("aria-checked", String(b.dataset.view === mode)));
    $("#side-tasks").hidden = mode !== "tasks";
    $("#side-factory").hidden = mode !== "factory";
    $("#view-factory").hidden = mode !== "factory";
  }

  function setMode(mode) {
    if (mode === "factory") {
      showMode("factory");
      $("#view-new").hidden = true;
      $("#view-session").hidden = true;
      syncWorld();
      window.Factory?.enter();
    } else if (S.current && session()) selectSession(S.current, { tab: S.tab });
    else showNewTask();
  }

  function leaveFactory() {
    if (S.mode !== "factory") return;
    showMode("tasks");
    window.Factory?.leave();
  }

  function showNewTask(prefillRepo) {
    leaveFactory();
    S.current = null;
    $("#greeting").textContent = greeting();
    $("#view-session").hidden = true;
    $("#view-new").hidden = false;
    renderSidebar();
    syncWorld();
    if (prefillRepo) $("#repo-input").value = prefillRepo;
    else if (!$("#repo-input").value && S.sessions[0]) $("#repo-input").value = S.sessions[0].repo;
    setTimeout(() => $("#task-input").focus(), 0);
  }

  async function selectSession(name, { tab } = {}) {
    leaveFactory();
    S.current = name;
    $("#view-new").hidden = true;
    $("#view-session").hidden = false;
    renderSidebar();
    if (!S.detail[name]) {
      $("#conversation").innerHTML = `<div class="loading"><span class="spinner"></span>Loading…</div>`;
      const view = await call("get_session", name);
      S.detail[name] = { events: view.events || [], run: view.run ?? null, seq: view.seq ?? null, diff: null, diffStale: true };
    }
    setTab(tab || "conversation");
    renderHeader();
    renderConversation({ forceBottom: true });
    updateComposer();
    if (!$("#composer-input").disabled) $("#composer-input").focus();
  }

  function setTab(tab) {
    S.tab = tab;
    $$(".tab").forEach((t) => t.setAttribute("aria-selected", String(t.dataset.tab === tab)));
    $("#tab-conversation").hidden = tab !== "conversation";
    $("#tab-changes").hidden = tab !== "changes";
    $("#tab-terminal").hidden = tab !== "terminal";
    $("#tab-preview").hidden = tab !== "preview";
    if (tab === "preview") openPreview();
    syncWorld();
    if (tab === "terminal") openTerminal();
    if (tab === "changes") {
      const d = S.detail[S.current];
      if (d && (d.diffStale || !d.diff) && !d.diffLoading) loadDiff();
      else renderChanges();
    }
  }

  function renderHeader() {
    const s = session();
    if (!s) return;
    $("#s-title").textContent = firstLine(s.task);
    $("#s-title").title = s.task;
    const pill = $("#s-status");
    pill.className = `status-pill ${s.status}`;
    pill.innerHTML = `<span class="dot ${s.status}"></span>${statusLabel[s.status] || s.status}`;
    $("#s-repo").textContent = repoShort(s.repo) || "—";
    $("#s-branch").textContent = s.branch || `from ${s.base_branch}`;
    $("#s-branch").title = s.branch || "";
    $("#view-pr-btn").hidden = !s.pr_url;
    $("#create-pr-btn").hidden = !!s.pr_url;
    $("#create-pr-btn").disabled = s.status !== "idle";
    $("#create-pr-btn").title = s.status === "running" ? "Wait for the agent to finish" : s.status === "ended" ? "This sandbox has shut down" : "";
    $("#ended-banner").hidden = s.status !== "ended";
    $("#idle-mins").textContent = Math.round((s.idle_timeout || 900) / 60);
    $("#term-live").hidden = !s.exec_running;
    $("#preview-live").hidden = !(S.detail[s.name]?.pv?.status?.running) || s.status === "ended";
    $("#term-branch").textContent = s.branch || s.base_branch;
    const n = S.detail[s.name]?.diff?.files?.length;
    $("#changes-count").hidden = !n;
    $("#changes-count").textContent = n || "";
    syncWorld();
  }

  function updateComposer() {
    const s = session();
    const input = $("#composer-input");
    const running = s?.status === "running";
    const ended = s?.status === "ended";
    const execing = !!s?.exec_running;
    input.disabled = running || ended || execing;
    $("#send-btn").disabled = running || ended || execing;
    $("#composer").classList.toggle("disabled", running || ended || execing);
    $("#composer").hidden = ended;
    input.placeholder = running ? "The agent is working…" : execing ? "A command is running in the Terminal tab…" : "Ask for changes or give more direction…";
    $("#composer-hint").textContent = running
      ? "You can send the next message when this turn finishes"
      : execing ? "Stop the command or wait for it to finish to message the agent" : "↩ to send · ⇧↩ for a new line";
    updateTermInput();
  }

  // ---------------------------------------------------------------- conversation
  function buildBlocks(events) {
    const blocks = [];
    let pending = [];
    let turn = 0;
    const last = () => blocks[blocks.length - 1];
    events.forEach((ev) => {
      switch (ev.type) {
        case "user":
          turn++;
          blocks.push({ kind: "user", ev });
          break;
        case "text":
          if (last()?.kind === "text") last().text += ev.text;
          else blocks.push({ kind: "text", text: ev.text || "" });
          break;
        case "tool_call": {
          const tool = { key: `${turn}:${blocks.length}:${last()?.kind === "tools" ? last().items.length : 0}`, ev, result: null };
          if (last()?.kind === "tools") last().items.push(tool);
          else blocks.push({ kind: "tools", items: [tool] });
          pending.push(tool);
          break;
        }
        case "tool_result": {
          const tool = pending.shift();
          if (tool) tool.result = ev;
          break;
        }
        case "status":
          blocks.push({ kind: "status", ev });
          break;
        case "preview":
          blocks.push({ kind: "preview", ev });
          break;
        case "error":
          blocks.push({ kind: "error", ev });
          break;
        case "done":
          pending.forEach((t) => { t.result = t.result || { status: "unknown", output: "" }; });
          pending = [];
          blocks.push({ kind: "done", ev });
          break;
      }
    });
    return blocks;
  }

  function toolHtml(t, fresh = false) {
    const def = TOOLS[t.ev.name] || { label: t.ev.name, icon: "tool", summary: (i) => JSON.stringify(i) };
    const input = t.ev.input || {};
    let summary = "";
    try { summary = def.summary(input) ?? ""; } catch { summary = ""; }
    const state = !t.result
      ? '<span class="tool-state"><span class="spinner"></span></span>'
      : t.result.status === "success"
        ? `<span class="tool-state ok" title="Succeeded">${ICONS.check}</span>`
        : t.result.status === "unknown"
          ? ""
          : `<span class="tool-state fail" title="Failed">${ICONS.x}</span>`;
    let inputText;
    if (t.ev.name === "shell") inputText = input.command;
    else if (t.ev.name === "write_file") inputText = input.content;
    else inputText = JSON.stringify(input, null, 2);
    const inputLabel = t.ev.name === "write_file" ? `Content — ${input.path || ""}` : "Input";
    const failed = t.result && t.result.status !== "success" && t.result.status !== "unknown";
    return `
      <div class="tool${S.openTools.has(t.key) ? " open" : ""}${fresh ? " enter" : ""}" data-key="${esc(t.key)}">
        <button class="tool-head" type="button">
          <span class="tool-icon">${ICONS[def.icon] || ICONS.tool}</span>
          <span class="tool-name">${esc(def.label)}</span>
          <span class="tool-summary">${esc(summary)}</span>
          ${state}
          ${ICONS.chev}
        </button>
        <div class="tool-body">
          <div class="label">${esc(inputLabel)}</div>
          <pre>${esc(inputText)}</pre>
          ${t.result ? `<div class="label">Output</div><pre class="${failed ? "fail" : ""}">${esc(t.result.output || "(no output)")}</pre>` : ""}
        </div>
      </div>`;
  }

  function renderConversation({ forceBottom = false } = {}) {
    const name = S.current;
    const d = S.detail[name];
    const s = session(name);
    if (!d || !s) return;
    const el = $("#conversation");
    const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 120;

    const blocks = buildBlocks(d.events);
    const running = s.status === "running";
    // New blocks (and new tool rows) fade in; on first open the last few cascade in.
    const seenBlocks = forceBottom ? Math.max(0, blocks.length - 6) : (d.shownBlocks ?? blocks.length);
    const seenTools = forceBottom ? Infinity : (d.shownTools ?? Infinity);
    let toolIdx = 0;
    const turn = (i, cls = "") => {
      const fresh = i >= seenBlocks;
      const delay = forceBottom && fresh ? ` style="animation-delay:${(i - seenBlocks) * 45}ms"` : "";
      return `<div class="turn${cls}${fresh ? " enter" : ""}"${delay}>`;
    };
    let html = "";
    blocks.forEach((b, i) => {
      if (b.kind === "user") {
        const pr = b.ev.kind === "pr";
        const label = b.ev.kind === "task" ? '<span class="label">Task</span>' : "";
        html += `${turn(i)}<div class="msg-user${pr ? " pr" : ""}">${label}${esc(b.ev.text)}</div></div>`;
      } else if (b.kind === "text") {
        html += `${turn(i, " msg-agent")}<div class="md">${window.renderMarkdown(b.text)}</div></div>`;
      } else if (b.kind === "tools") {
        const items = b.items.map((t) => toolHtml(t, toolIdx++ >= seenTools)).join("");
        html += `${turn(i)}<div class="tools">${items}</div></div>`;
      } else if (b.kind === "preview") {
        const e = b.ev;
        const n = (e.console_errors || []).length;
        html += `${turn(i)}<button class="pv-card" type="button" data-shot-id="${esc(e.id)}" title="Open in the Preview tab">
          <span class="pv-card-img vp-${esc(e.viewport)}"><img data-shot="${esc(e.id)}" alt=""></span>
          <span class="pv-card-txt"><strong>${ICONS.camera}Screenshot</strong><span>${esc(e.path || "/")} · ${esc(VIEWPORTS[e.viewport] || e.viewport)} · ${esc(e.title || "")}</span>
          ${n ? `<span class="warn">${n} console error${n === 1 ? "" : "s"}</span>` : ""}</span></button></div>`;
      } else if (b.kind === "status") {
        html += `${turn(i)}<div class="sys-line">${ICONS.info}${esc(b.ev.message)}</div></div>`;
      } else if (b.kind === "error") {
        html += `${turn(i)}<div class="err">${ICONS.alert}<div>${esc(b.ev.message)}</div></div></div>`;
      } else if (b.kind === "done") {
        const bits = [];
        if (b.ev.duration != null) bits.push(`${b.ev.duration < 60 ? `${b.ev.duration}s` : `${Math.floor(b.ev.duration / 60)}m ${Math.round(b.ev.duration % 60)}s`}`);
        if (b.ev.input_tokens || b.ev.output_tokens) bits.push(`${fmtNum((b.ev.input_tokens || 0) + (b.ev.output_tokens || 0))} tokens`);
        html += `${turn(i)}<div class="done-line">${bits.length ? `Finished · ${bits.join(" · ")}` : "Finished"}</div></div>`;
        const isLast = i === blocks.length - 1;
        if (isLast && !running && s.status === "idle" && !s.pr_url && s.branch) {
          html += `
            <div class="turn${i >= seenBlocks ? " enter" : ""}"><div class="review-card">
              <span class="tool-icon">${ICONS.diff}</span>
              <div class="txt"><strong>Ready for review</strong><span>Check the diff, ask for changes, or open a pull request.</span></div>
              <button class="btn btn-secondary btn-sm" data-action="review">Review changes</button>
              <button class="btn btn-primary btn-sm" data-action="create-pr">Create PR</button>
            </div></div>`;
        }
      }
    });
    if (running) {
      html += `<div class="turn"><div class="working"><span class="orbit-loader"><i></i><i></i><i></i></span><span class="shimmer">Working in the sandbox…</span></div></div>`;
    }
    if (!html) html = `<div class="empty-state"><h4>No messages yet</h4></div>`;
    el.innerHTML = html;
    d.shownBlocks = blocks.length;
    d.shownTools = toolIdx;
    hydrateShots(el, name);
    if (forceBottom || nearBottom) {
      el.style.scrollBehavior = "auto";
      el.scrollTop = el.scrollHeight;
      el.style.scrollBehavior = "";
    }
  }

  let renderQueued = false;
  function queueRender() {
    if (renderQueued) return;
    renderQueued = true;
    requestAnimationFrame(() => { renderQueued = false; renderConversation(); });
  }

  // ---------------------------------------------------------------- changes
  function parseDiff(text) {
    const files = [];
    let f = null;
    let oldLn = 0, newLn = 0;
    for (const line of (text || "").split("\n")) {
      const head = line.match(/^diff --git a\/(.+?) b\/(.+)$/);
      if (head) {
        f = { path: head[2], oldPath: head[1], status: "M", add: 0, del: 0, rows: [], binary: false };
        files.push(f);
        continue;
      }
      if (!f) continue;
      if (line.startsWith("new file mode")) { f.status = "A"; continue; }
      if (line.startsWith("deleted file mode")) { f.status = "D"; continue; }
      if (line.startsWith("rename from")) { f.status = "R"; continue; }
      if (line.startsWith("Binary files")) { f.binary = true; continue; }
      if (/^(index |--- |\+\+\+ |similarity |rename to|old mode|new mode)/.test(line)) continue;
      const hunk = line.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)$/);
      if (hunk) {
        oldLn = +hunk[1]; newLn = +hunk[2];
        f.rows.push({ t: "hunk", text: line });
        continue;
      }
      if (line.startsWith("+")) { f.rows.push({ t: "add", n: null, m: newLn++, text: line.slice(1) }); f.add++; }
      else if (line.startsWith("-")) { f.rows.push({ t: "del", n: oldLn++, m: null, text: line.slice(1) }); f.del++; }
      else if (line.startsWith(" ")) { f.rows.push({ t: "ctx", n: oldLn++, m: newLn++, text: line.slice(1) }); }
    }
    return files;
  }

  async function loadDiff() {
    const name = S.current;
    const d = S.detail[name];
    const s = session(name);
    if (!d || !s) return;
    if (s.status === "ended") { d.diff = null; d.diffError = "ended"; renderChanges(); return; }
    d.diffLoading = true;
    renderChanges();
    try {
      const raw = await api().get_diff(name);
      d.diff = { ...raw, files: parseDiff(raw.diff) };
      d.diffError = null;
      d.diffStale = false;
      const sess = session(name);
      if (sess && raw.branch) sess.branch = raw.branch;
    } catch (e) {
      d.diffError = errMsg(e);
    } finally {
      d.diffLoading = false;
    }
    if (S.current === name) { renderHeader(); renderChanges(); }
  }

  function renderChanges() {
    const d = S.detail[S.current];
    const s = session();
    const body = $("#changes-body");
    const summary = $("#changes-summary");
    body.classList.remove("single");
    $("#refresh-diff").disabled = !s || s.status === "ended" || d?.diffLoading;

    if (!d || d.diffLoading) {
      summary.innerHTML = "";
      body.classList.add("single");
      body.innerHTML = `<div class="loading"><span class="spinner"></span>Loading changes from the sandbox…</div>`;
      return;
    }
    if (d.diffError) {
      summary.innerHTML = "";
      body.classList.add("single");
      const ended = d.diffError === "ended";
      body.innerHTML = `
        <div class="empty-state">
          ${ICONS.moon}
          <h4>${ended ? "This sandbox has shut down" : "Couldn't load changes"}</h4>
          <p>${ended ? "Its checkout is gone, so there's nothing left to diff." : esc(d.diffError)}</p>
          ${ended && s?.pr_url ? '<button class="btn btn-secondary btn-sm" data-action="view-pr">View pull request on GitHub</button>' : ""}
          ${!ended ? '<button class="btn btn-secondary btn-sm" data-action="refresh-diff">Try again</button>' : ""}
        </div>`;
      return;
    }
    if (!d.diff) { body.innerHTML = ""; summary.innerHTML = ""; return; }

    const { files, commits = [], untracked = [], branch, base, truncated } = d.diff;
    const adds = files.reduce((a, f) => a + f.add, 0);
    const dels = files.reduce((a, f) => a + f.del, 0);
    summary.innerHTML = `
      <span class="branch">${esc(branch)}</span>
      <span>into <span class="branch">${esc(base)}</span></span>
      <span>${commits.length} commit${commits.length === 1 ? "" : "s"}</span>
      <span>${files.length} file${files.length === 1 ? "" : "s"}</span>
      <span><span class="n-add">+${adds}</span> <span class="n-del">−${dels}</span></span>`;

    if (!files.length && !untracked.length) {
      body.classList.add("single");
      body.innerHTML = `
        <div class="empty-state">
          ${ICONS.diff}
          <h4>No changes yet</h4>
          <p>Nothing on this branch differs from <code>${esc(base)}</code>. Ask the agent to make a change in the conversation.</p>
        </div>`;
      return;
    }

    const nav = `
      <div class="file-nav">
        <div class="group-label">Files</div>
        ${files.map((f, i) => `
          <button class="file-link" data-file="${i}" title="${esc(f.path)}">
            <span class="file-badge ${f.status}">${f.status}</span>
            <span class="fname">${esc(f.path)}</span>
            <span class="counts"><span class="n-add" style="color:var(--green)">+${f.add}</span> <span style="color:var(--red)">−${f.del}</span></span>
          </button>`).join("")}
        ${untracked.map((p) => `
          <div class="file-link" title="Not committed yet — not included in the diff">
            <span class="file-badge U">U</span><span class="fname">${esc(p)}</span>
          </div>`).join("")}
        ${commits.length ? `<div class="group-label">Commits</div>${commits.map((c) => {
          const [sha, ...rest] = c.split(" ");
          return `<div class="commit"><code>${esc(sha)}</code><span title="${esc(rest.join(" "))}">${esc(rest.join(" "))}</span></div>`;
        }).join("")}` : ""}
      </div>`;

    const fileHtml = (f, i) => {
      const rows = f.binary
        ? `<div class="diff-note">Binary file — not shown.</div>`
        : `<table class="diff-table">${f.rows.map((r) => r.t === "hunk"
          ? `<tr class="hunk"><td class="ln"></td><td class="ln"></td><td class="code">${esc(r.text)}</td></tr>`
          : `<tr class="${r.t}"><td class="ln">${r.n ?? ""}</td><td class="ln">${r.m ?? ""}</td><td class="code" data-sign="${r.t === "add" ? "+" : r.t === "del" ? "−" : " "}">${esc(r.text) || " "}</td></tr>`).join("")}</table>`;
      return `
        <div class="diff-file" id="diff-file-${i}">
          <div class="diff-file-head">
            <span class="file-badge ${f.status}">${f.status}</span>
            <span class="path" title="${esc(f.path)}">${esc(f.status === "R" ? `${f.oldPath} → ${f.path}` : f.path)}</span>
            <span style="color:var(--green)">+${f.add}</span><span style="color:var(--red)">−${f.del}</span>
          </div>
          ${rows}
        </div>`;
    };

    body.innerHTML = `${nav}<div class="diff" id="diff-scroll">
      ${files.map(fileHtml).join("")}
      ${untracked.length ? `<div class="diff-note">${untracked.length} untracked file${untracked.length === 1 ? " isn't" : "s aren't"} committed yet, so ${untracked.length === 1 ? "it isn't" : "they aren't"} shown: ${untracked.map(esc).join(", ")}. Ask the agent to commit ${untracked.length === 1 ? "it" : "them"} if ${untracked.length === 1 ? "it belongs" : "they belong"} in the PR.</div>` : ""}
      ${truncated ? `<div class="diff-note">The diff is too large to show in full. Pull the branch locally to see all of it.</div>` : ""}
    </div>`;
  }

  // ---------------------------------------------------------------- terminal
  const TERM_MAX_CHARS = 400000; // per run shown in the UI; older output is trimmed from the top

  // Tiny ANSI renderer: SGR colors/bold/dim/italic/underline; other escapes are dropped.
  function ansiToHtml(text, st) {
    let out = "";
    let i = 0;
    const re = /\x1b\[([0-9;?]*)([A-Za-z])|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Za-z0-9]|\x1b[=>]/g;
    const open = () => {
      const cls = [];
      if (st.b) cls.push("ansi-b"); if (st.d) cls.push("ansi-d"); if (st.i) cls.push("ansi-i"); if (st.u) cls.push("ansi-u");
      if (st.fg) cls.push(`ansi-${st.fg}`);
      return cls.length ? `<span class="${cls.join(" ")}">` : "";
    };
    let span = open();
    const flush = (seg) => { if (seg) out += span + esc(seg) + (span ? "</span>" : ""); };
    let m;
    while ((m = re.exec(text))) {
      flush(text.slice(i, m.index));
      i = re.lastIndex;
      if (m[2] !== "m") continue;
      const codes = (m[1] || "0").split(";").map((c) => +c || 0);
      for (let k = 0; k < codes.length; k++) {
        const c = codes[k];
        if (c === 0) { st.b = st.d = st.i = st.u = false; st.fg = null; }
        else if (c === 1) st.b = true; else if (c === 2) st.d = true; else if (c === 3) st.i = true; else if (c === 4) st.u = true;
        else if (c === 22) st.b = st.d = false; else if (c === 23) st.i = false; else if (c === 24) st.u = false;
        else if ((c >= 30 && c <= 37) || (c >= 90 && c <= 97)) st.fg = c;
        else if (c === 39) st.fg = null;
        else if (c === 38 || c === 48) k += codes[k + 1] === 5 ? 2 : 4; // 256/truecolor: skip its args
      }
      span = open();
    }
    flush(text.slice(i));
    return out;
  }

  // Emulate carriage returns within a chunk so progress bars overwrite themselves.
  const collapseCR = (t) => t.replace(/[^\n]*\r(?!\n)/g, "");

  function runOutputHtml(run) {
    let total = 0;
    let start = run.chunks.length;
    while (start > 0 && total < TERM_MAX_CHARS) total += run.chunks[--start][1].length;
    const st = { stdout: {}, stderr: {}, system: {} };
    let html = start > 0 ? `<div class="run-note">… earlier output trimmed</div>` : "";
    for (let k = start; k < run.chunks.length; k++) {
      const [stream, text] = run.chunks[k];
      html += `<span class="s-${stream}">${ansiToHtml(collapseCR(text), st[stream] || (st[stream] = {}))}</span>`;
    }
    return html;
  }

  function runMetaHtml(run) {
    if (run.status === "running") return `<span class="spinner"></span><span>Running…</span>`;
    if (run.status === "error") return `<span class="code-bad">${esc(run.error || "Failed")}</span>`;
    const dur = run.duration == null ? "" : run.duration < 60 ? `${run.duration}s` : `${Math.floor(run.duration / 60)}m ${Math.round(run.duration % 60)}s`;
    let label;
    if (run.timed_out) label = `<span class="code-bad">Timed out</span>`;
    else if (run.killed) label = `<span class="code-bad">Stopped</span>`;
    else label = `<span class="${run.code === 0 ? "code-ok" : "code-bad"}">${run.code === 0 ? "✓ exit 0" : `✗ exit ${run.code}`}</span>`;
    return `${label}${dur ? `<span>·</span><span>${dur}</span>` : ""}${run.truncated ? "<span>·</span><span>output capped</span>" : ""}`;
  }

  function runHtml(run) {
    return `
      <div class="run" data-key="${esc(run.key)}">
        <div class="run-head"><span class="sym">$</span><span class="cmd">${esc(run.command)}</span>
          <button class="again" type="button" data-cmd="${esc(run.command)}">Run again</button></div>
        <pre class="run-out">${runOutputHtml(run)}</pre>
        <div class="run-meta">${runMetaHtml(run)}</div>
      </div>`;
  }

  function renderTerminal({ forceBottom = false } = {}) {
    const d = S.detail[S.current];
    const el = $("#term-output");
    if (!d) return;
    if (!d.runs) { el.innerHTML = `<div class="term-empty"><span class="spinner"></span></div>`; return; }
    if (!d.runs.length) {
      const s = session();
      el.innerHTML = `
        <div class="term-empty">
          <h4>Run code in the sandbox</h4>
          <p>Commands run in this task's checkout of <b>${esc(repoShort(s?.repo))}</b>, on the agent's branch, with output streamed here as it happens. Nothing you run here goes to the agent.</p>
          <div class="chips">
            ${["ls -la", "git status", "git log --oneline -5", "python -m pytest -q", "python -m unittest -v"].map((c) => `<button class="chip" type="button" data-cmd="${esc(c)}">${esc(c)}</button>`).join("")}
          </div>
        </div>`;
      return;
    }
    const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
    el.innerHTML = d.runs.map(runHtml).join("");
    if (forceBottom || nearBottom) el.scrollTop = el.scrollHeight;
  }

  // Re-render only the live run while it streams.
  let termQueued = false;
  function queueTermRender(key) {
    if (termQueued) return;
    termQueued = true;
    requestAnimationFrame(() => {
      termQueued = false;
      const d = S.detail[S.current];
      const run = d?.runs?.find((r) => r.key === key);
      const node = run && $(`#term-output .run[data-key="${CSS.escape(key)}"]`);
      if (!node) return renderTerminal();
      const el = $("#term-output");
      const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
      node.querySelector(".run-out").innerHTML = runOutputHtml(run);
      node.querySelector(".run-meta").innerHTML = runMetaHtml(run);
      if (nearBottom) el.scrollTop = el.scrollHeight;
    });
  }

  async function openTerminal() {
    const name = S.current;
    const d = S.detail[name];
    if (!d) return;
    updateTermInput();
    if (!d.runs) {
      renderTerminal();
      try { d.runs = await api().get_runs(name); } catch (e) { d.runs = []; toast(errMsg(e), "error"); }
      d.history = d.runs.map((r) => r.command);
    }
    if (S.current === name && S.tab === "terminal") {
      renderTerminal({ forceBottom: true });
      setTimeout(() => { if (!$("#term-cmd").disabled) $("#term-cmd").focus(); }, 0);
    }
  }

  function updateTermInput() {
    const s = session();
    if (!s) return;
    const input = $("#term-cmd");
    const execing = !!s.exec_running;
    const blocked = s.status === "running" || s.status === "ended";
    input.disabled = execing || blocked;
    $("#term-run").hidden = execing;
    $("#term-run").disabled = blocked;
    $("#term-stop").hidden = !execing;
    $("#term-hint").textContent = s.status === "running" ? "The agent is working in the repo — wait for it to finish"
      : s.status === "ended" ? "This sandbox has shut down"
      : execing ? "Running…" : "↩ run · ↑ history";
  }

  async function runCommand(cmd) {
    const input = $("#term-cmd");
    const command = (cmd ?? input.value).trim();
    if (!command || input.disabled) return;
    const d = S.detail[S.current];
    input.value = "";
    d.histPos = null;
    if (d.history && d.history[d.history.length - 1] !== command) d.history.push(command);
    try { await call("run_command", S.current, command); } catch { input.value = command; }
  }

  async function stopCommand() {
    $("#term-stop").disabled = true;
    try { await call("stop_command", S.current); } finally { $("#term-stop").disabled = false; }
  }

  function onTermEvent(name, ev) {
    const d = S.detail[name];
    if (!d || !d.runs) return; // get_runs() will return it in full when the tab opens
    if (ev.type === "term_start") {
      if (name === S.current && S.tab === "terminal" && world) {
        const r = $("#term-form").getBoundingClientRect();
        world.shockwave(r.left + 40, r.top, 0.9);
      }
      if (!d.runs.some((r) => r.key === ev.key)) d.runs.push({ ...ev, type: undefined, chunks: [], status: "running" });
      if (name === S.current && S.tab === "terminal") renderTerminal({ forceBottom: true });
      return;
    }
    const run = d.runs.find((r) => r.key === ev.key);
    if (!run) return;
    if (ev.type === "term_output") {
      if (ev.n < run.chunks.length) return; // already in the snapshot
      run.chunks.push([ev.stream, ev.text]);
    } else if (ev.type === "term_exit") {
      const { type, ...fields } = ev;
      Object.assign(run, fields);
      if (name === S.current && S.tab === "terminal") world?.spark($("#term-form"), run.status === "done" && run.code === 0 ? "ok" : "fail", 24);
      if (name !== S.current || S.tab !== "terminal") {
        const ok = run.status === "done" && run.code === 0;
        toast(`${ok ? "Command finished" : "Command failed"}: ${run.command.slice(0, 50)}`, ok ? "success" : "error");
      }
    }
    if (name === S.current && S.tab === "terminal") queueTermRender(run.key);
  }

  // ---------------------------------------------------------------- preview
  // The sandbox runs the repo's web app in the background and screenshots it
  // with headless Chromium. Per session: d.pv = { status, shots, sel, busy,
  // editing, showLog, openErrors, error, stale }. Images load lazily by id.
  const VIEWPORTS = { desktop: "Desktop", tablet: "Tablet", phone: "Phone" };
  const pvImages = new Map(); // "name:id" -> data URL or pending Promise

  const pvState = (name = S.current) => {
    const d = S.detail[name];
    if (!d) return null;
    return d.pv || (d.pv = { status: null, shots: null, sel: null, busy: null, editing: false, showLog: false, openErrors: false, error: null, stale: true });
  };

  function loadShotImage(name, id) {
    const key = `${name}:${id}`;
    const hit = pvImages.get(key);
    if (typeof hit === "string") return Promise.resolve(hit);
    if (hit) return hit;
    const p = api().get_preview_image(name, id).then((url) => { pvImages.set(key, url); return url; }, (e) => { pvImages.delete(key); throw e; });
    pvImages.set(key, p);
    return p;
  }

  // Fill in <img data-shot> elements inside `root` (sync when cached, so re-renders don't flicker).
  function hydrateShots(root, name = S.current) {
    $$("img[data-shot]", root).forEach((img) => {
      const cached = pvImages.get(`${name}:${img.dataset.shot}`);
      if (typeof cached === "string") { img.src = cached; return; }
      loadShotImage(name, img.dataset.shot).then((url) => { if (img.isConnected) img.src = url; }, () => img.classList.add("broken"));
    });
  }

  function addShot(name, shot) {
    const pv = pvState(name);
    if (!pv) return;
    if (pv.shots && !pv.shots.some((s) => s.id === shot.id)) pv.shots.push(shot);
    pv.sel = shot.id;
    pv.stale = true;
  }

  async function openPreview() {
    const name = S.current;
    const pv = pvState(name);
    if (!pv) return;
    renderPreview();
    const s = session(name);
    const jobs = [];
    if (!pv.shots) jobs.push(api().get_previews(name).then((list) => { pv.shots = list; if (!pv.sel && list.length) pv.sel = list[list.length - 1].id; }, () => { pv.shots = []; }));
    if (s?.status !== "ended" && (pv.stale || !pv.status)) jobs.push(refreshPreviewStatus(name, { render: false }));
    await Promise.all(jobs);
    if (S.current === name && S.tab === "preview") renderPreview();
  }

  async function refreshPreviewStatus(name = S.current, { render = true } = {}) {
    const pv = pvState(name);
    if (!pv || session(name)?.status === "ended") return;
    try {
      pv.status = await api().preview_status(name);
      pv.error = null;
      pv.stale = false;
    } catch (e) {
      pv.error = errMsg(e);
    }
    if (render && S.current === name) { renderHeader(); if (S.tab === "preview") renderPreview(); }
  }

  function serverChip(pv, ended) {
    const st = pv.status;
    if (ended) return `<span class="dot ended"></span>Sandbox shut down`;
    if (pv.busy === "starting") return `<span class="spinner"></span>Starting…`;
    if (pv.busy === "stopping") return `<span class="spinner"></span>Stopping…`;
    if (!st) return pv.error ? `<span class="dot unknown"></span>Unavailable` : `<span class="spinner"></span>Checking…`;
    if (st.running && st.ready) return `<span class="dot idle"></span>Running`;
    if (st.running) return `<span class="dot running"></span>Booting…`;
    return `<span class="dot ended"></span>Not running`;
  }

  function relTime(ts) {
    const s = Math.max(0, Date.now() / 1000 - ts);
    if (s < 45) return "just now";
    if (s < 3600) return `${Math.round(s / 60)}m ago`;
    return new Date(ts * 1000).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
  }

  function startFormHtml(pv, st) {
    const sug = (st?.command && !st.running ? { command: st.command, port: st.port } : null) || st?.suggestion || { command: "", port: 3000 };
    const current = pv.editing && st?.running ? { command: st.command, port: st.port } : sug;
    const failed = st && (st.error || (!st.running && st.exit_code != null));
    const starting = pv.busy === "starting";
    return `
      <div class="pv-start">
        <form class="pv-start-card" id="pv-start-form" autocomplete="off">
          <div class="pv-start-art">${ICONS.camera}</div>
          <h4>${pv.editing ? "Restart the app" : "Run the app to preview it"}</h4>
          <p>The sandbox runs your dev server in the background and takes screenshots of it in a headless browser. When the agent works on UI, it starts the app and checks its screenshots on its own.</p>
          <div class="pv-start-row">
            <label class="field pv-cmd"><span>Command</span><input id="pv-cmd" value="${esc(current.command)}" spellcheck="false" ${starting ? "disabled" : ""}></label>
            <label class="field pv-port"><span>Port</span><input id="pv-port" value="${esc(current.port)}" inputmode="numeric" ${starting ? "disabled" : ""}></label>
          </div>
          <div class="pv-start-actions">
            ${starting ? `<span class="loading-line"><span class="spinner"></span>Starting… installing dependencies can take a few minutes.</span>` : ""}
            <span class="spacer"></span>
            ${pv.editing && !starting ? `<button type="button" class="btn btn-ghost btn-sm" data-pv="cancel-edit">Cancel</button>` : ""}
            <button type="submit" class="btn btn-primary" ${starting ? "disabled" : ""}>${pv.editing ? "Restart" : "Start the app"}</button>
          </div>
          ${failed && !starting ? `<div class="err">${ICONS.alert}<div>${esc(st.error || `The app exited with code ${st.exit_code}.`)}</div></div>` : ""}
          ${failed && st.log && !starting ? `<pre class="pv-log">${esc(st.log)}</pre>` : ""}
        </form>
      </div>`;
  }

  function renderPreview() {
    const name = S.current;
    const pv = pvState(name);
    const s = session(name);
    if (!pv || !s) return;
    const st = pv.status;
    const ended = s.status === "ended";
    const running = !!st?.running;

    $("#pv-server").innerHTML = serverChip(pv, ended);
    $("#pv-server").title = st?.command ? `${st.command}  (port ${st.port})` : "";
    $("#pv-host").textContent = st?.port ? `localhost:${st.port}` : "localhost";
    $$("#pv-viewport button").forEach((b) => b.setAttribute("aria-checked", String(b.dataset.vp === S.pvView.viewport)));
    $("#pv-full").checked = S.pvView.full;
    $("#pv-capture").disabled = ended || !running || !!pv.busy;
    $("#pv-more").disabled = ended || !st;
    $$("#pv-menu [data-pv='stop'], #pv-menu [data-pv='log']").forEach((b) => (b.hidden = !running));

    const body = $("#pv-body");
    const shots = pv.shots || [];
    if (pv.error && !st && !shots.length) {
      body.innerHTML = `<div class="empty-state">${ICONS.alert}<h4>Couldn't reach the sandbox</h4><p>${esc(pv.error)}</p><button class="btn btn-secondary btn-sm" data-pv="retry">Try again</button></div>`;
      return;
    }
    if (!pv.shots || (!st && !ended && !pv.error)) {
      body.innerHTML = `<div class="loading"><span class="spinner"></span>Checking the sandbox…</div>`;
      return;
    }
    if (!ended && (pv.editing || (!running && !shots.length) || pv.busy === "starting")) {
      body.innerHTML = startFormHtml(pv, st);
      return;
    }
    if (!shots.length) {
      body.innerHTML = ended
        ? `<div class="empty-state">${ICONS.moon}<h4>This sandbox has shut down</h4><p>No screenshots were taken before it did.</p></div>`
        : `<div class="empty-state pv-empty">${ICONS.camera}<h4>The app is ${st.ready ? "running" : "starting"}</h4><p>Pick a page and a screen size, then capture it.</p><button class="btn btn-primary btn-sm" data-pv="capture" ${pv.busy ? "disabled" : ""}>Capture ${esc($("#pv-path").value || "/")}</button></div>`;
      return;
    }

    const shot = shots.find((x) => x.id === pv.sel) || shots[shots.length - 1];
    const errs = [...(shot.console_errors || []), ...(shot.failed_requests || []).map((r) => `Request failed: ${r}`)];
    const vpIcon = (vp) => $(`#pv-viewport [data-vp="${vp}"] svg`)?.outerHTML || "";
    body.innerHTML = `
      <div class="pv-main">
        <div class="pv-stage">
          ${!running && !ended ? `<div class="pv-note">The app isn't running, so these are earlier screenshots. <button class="linkish" data-pv="restart">Start it again</button></div>` : ""}
          ${ended ? `<div class="pv-note">The sandbox has shut down; these are the screenshots taken before it did.</div>` : ""}
          <div class="pv-frame vp-${esc(shot.viewport)}${pv.busy === "capturing" ? " capturing" : ""}">
            <div class="pv-chrome"><i></i><i></i><i></i><span title="${esc(shot.url)}">${esc(shot.url || shot.path)}</span></div>
            <div class="pv-shot"><img data-shot="${esc(shot.id)}" alt="Screenshot of ${esc(shot.path)}"></div>
          </div>
          <div class="pv-meta">
            <strong>${esc(shot.title || "Untitled page")}</strong>
            ${shot.status ? `<span class="${shot.status >= 400 ? "bad" : ""}">HTTP ${shot.status}</span>` : ""}
            <span>${shot.width}×${shot.height}${shot.full_page ? " · full page" : ""}</span>
            <span>${shot.source === "agent" ? "by the agent" : "by you"} · ${relTime(shot.ts)}</span>
            ${errs.length ? `<button class="pv-errs" data-pv="errors">${ICONS.alert}${errs.length} problem${errs.length === 1 ? "" : "s"}</button>` : `<span class="ok">${ICONS.check}No console errors</span>`}
          </div>
          ${errs.length && pv.openErrors ? `<pre class="pv-log errs">${esc(errs.join("\n"))}</pre>` : ""}
          ${pv.showLog && st?.log ? `<div class="pv-log-head">Server log <button class="linkish" data-pv="log">Hide</button></div><pre class="pv-log">${esc(st.log)}</pre>` : ""}
        </div>
        <aside class="pv-strip">
          <div class="group-label">Screenshots</div>
          ${shots.slice().reverse().map((x) => `
            <button class="pv-thumb${x.id === shot.id ? " active" : ""}" data-shot-id="${esc(x.id)}" title="${esc(x.title || x.path)}">
              <span class="pv-thumb-img vp-${esc(x.viewport)}"><img data-shot="${esc(x.id)}" alt=""></span>
              <span class="pv-thumb-txt">
                <span class="p">${vpIcon(x.viewport)}${esc(x.path)}</span>
                <span class="t">${x.source === "agent" ? "Agent" : "You"} · ${relTime(x.ts)}${(x.console_errors || []).length ? ` · <b>${x.console_errors.length} err</b>` : ""}</span>
              </span>
            </button>`).join("")}
        </aside>
      </div>`;
    hydrateShots(body, name);
  }

  async function startPreviewServer() {
    const name = S.current;
    const pv = pvState(name);
    const command = $("#pv-cmd")?.value || "";
    const port = $("#pv-port")?.value || "";
    pv.busy = "starting";
    renderPreview();
    try {
      pv.status = await call("preview_start", name, command, port);
      if (!pv.status.error) pv.editing = false;
    } catch { /* toast shown */ } finally {
      pv.busy = null;
    }
    if (S.current !== name) return;
    renderHeader();
    renderPreview();
    if (pv.status?.running && pv.status.ready && !pv.status.error) capturePreview();
  }

  async function capturePreview() {
    const name = S.current;
    const pv = pvState(name);
    if (!pv || pv.busy || !pv.status?.running) return;
    pv.busy = "capturing";
    renderPreview();
    try {
      const shot = await call("preview_capture", name, $("#pv-path").value.trim() || "/", S.pvView.viewport, S.pvView.full);
      pvImages.delete(`${name}:${shot.id}`);
      if (!pv.shots) pv.shots = [];
      addShot(name, shot);
      pv.stale = false;
      world?.ping();
    } catch {
      refreshPreviewStatus(name, { render: false });
    } finally {
      pv.busy = null;
    }
    if (S.current === name && S.tab === "preview") renderPreview();
  }

  async function stopPreviewServer() {
    const name = S.current;
    const pv = pvState(name);
    pv.busy = "stopping";
    renderPreview();
    try { pv.status = await call("preview_stop", name); } catch { /* toast shown */ } finally { pv.busy = null; }
    if (S.current === name) { renderHeader(); if (S.tab === "preview") renderPreview(); }
  }

  function previewAction(action, el) {
    const pv = pvState();
    if (!pv) return;
    $("#pv-menu").hidden = true;
    if (action === "capture") capturePreview();
    else if (action === "retry") { pv.error = null; pv.stale = true; openPreview(); }
    else if (action === "stop") stopPreviewServer();
    else if (action === "restart") { pv.editing = true; renderPreview(); setTimeout(() => $("#pv-cmd")?.focus(), 0); }
    else if (action === "cancel-edit") { pv.editing = false; renderPreview(); }
    else if (action === "errors") { pv.openErrors = !pv.openErrors; renderPreview(); }
    else if (action === "log") {
      pv.showLog = !pv.showLog;
      renderPreview();
      if (pv.showLog) refreshPreviewStatus();
    }
  }

  // ---------------------------------------------------------------- live events
  window.cloudagent = {
    onEvent(name, ev, meta) {
      if (ev.type === "session") {
        const s = session(name);
        const hadPr = !!s?.pr_url;
        const wasRunning = s?.status === "running";
        if (s) {
          const { type, ...fields } = ev;
          Object.assign(s, fields);
        }
        renderSidebar();
        if (name === S.current) { renderHeader(); updateComposer(); queueRender(); }
        if ("exec_running" in ev && !ev.exec_running && S.detail[name]) S.detail[name].diffStale = true;
        if (ev.status === "idle" || ev.status === "ended") {
          const d = S.detail[name];
          if (d) d.diffStale = true;
          if (name === S.current && S.tab === "changes") loadDiff();
          if (d?.pv?.stale && name === S.current && ev.status === "idle") refreshPreviewStatus(name);
          if (name !== S.current && ev.status === "idle") toast(`“${firstLine(s?.task).slice(0, 60)}” finished`, "success");
        }
        if (ev.pr_url && !hadPr) { toast("Pull request opened", "success"); world?.celebrate(); }
        else if (wasRunning && ev.status === "idle" && name === S.current && S.tab === "conversation" && world) world.burst(...convoAnchor(), { count: 18 });
        return;
      }
      if (ev.type.startsWith("term_")) return onTermEvent(name, ev);
      const d = S.detail[name];
      if (!d) return; // not loaded yet; get_session will return it in full
      if (meta && d.run === meta.run && d.seq != null && meta.seq <= d.seq) return; // already in the snapshot
      if (ev.type === "text" && d.events.length && d.events[d.events.length - 1].type === "text") {
        d.events[d.events.length - 1] = { ...d.events[d.events.length - 1], text: d.events[d.events.length - 1].text + ev.text };
      } else {
        d.events.push(ev);
      }
      if (ev.type === "tool_result") d.diffStale = true;
      if (ev.type === "preview") {
        addShot(name, ev);
        if (name === S.current && S.tab === "preview") renderPreview();
      }
      if (ev.type === "tool_call" && /preview_server$/.test(ev.name || "") && d.pv) d.pv.stale = true;
      if (name === S.current) {
        queueRender();
        if (world && S.tab === "conversation") {
          if (ev.type === "tool_call") world.ping();
          else if (ev.type === "tool_result" && ev.status !== "success") world.burst(...convoAnchor(), { count: 10, hue: 2, spread: 2.5 });
          else if (ev.type === "error") world.shockwave(...convoAnchor());
        }
      }
    },
  };

  // ---------------------------------------------------------------- actions
  async function startTask(e) {
    e?.preventDefault();
    const btn = $("#start-btn");
    if (btn.disabled) return;
    const task = $("#task-input").value;
    const repo = $("#repo-input").value;
    const branch = $("#branch-input").value;
    btn.disabled = true;
    if (task.trim() && repo.trim()) world?.warp();
    try {
      const view = await call("start_task", repo, branch, task);
      S.sessions.unshift(view);
      S.detail[view.name] = { events: [], run: null, seq: null, diff: null, diffStale: true };
      $("#task-input").value = "";
      world?.charge(0);
      await selectSession(view.name);
      await call("run_pending", view.name);
    } catch { /* toast already shown */ } finally {
      btn.disabled = false;
    }
  }

  async function sendMessage(e) {
    e?.preventDefault();
    const input = $("#composer-input");
    const text = input.value.trim();
    if (!text || input.disabled) return;
    input.value = "";
    autosize(input);
    try {
      await call("send_message", S.current, text);
    } catch {
      input.value = text;
      autosize(input);
    }
  }

  function openModal(id) {
    $(id).hidden = false;
    setTimeout(() => $(`${id} input`)?.focus(), 0);
  }
  /** Close every dialog, and with Settings the open list of its model picker, which is not inside the dialog. */
  function closeModals() {
    MS.list?.close();
    $$(".modal").forEach((m) => (m.hidden = true));
  }

  /** Ask before something that can't be taken back. `option` adds a checkbox; read it from
   *  #confirm-option after this resolves true. `no` names the way out (default "Cancel"). */
  function confirmDialog({ title, body, ok, no = "Cancel", option = null }) {
    return new Promise((resolve) => {
      $("#confirm-title").textContent = title;
      $("#confirm-body").textContent = body;
      $("#confirm-ok").textContent = ok;
      $("#confirm-no").textContent = no;
      $("#confirm-option-row").hidden = !option;
      $("#confirm-option-label").textContent = option?.label || "";
      $("#confirm-option").checked = !!option?.checked;
      $("#confirm-modal").hidden = false;
      const done = (v) => { $("#confirm-modal").hidden = true; $("#confirm-ok").onclick = null; resolve(v); };
      $("#confirm-ok").onclick = () => done(true);
      $$("#confirm-modal [data-close]").forEach((b) => (b.onclick = () => done(false)));
      $("#confirm-ok").focus();
    });
  }

  function openPrModal() {
    const s = session();
    if (!s || s.status !== "idle") return;
    $("#pr-branch").textContent = s.branch || "the working branch";
    $("#pr-base").textContent = s.base_branch;
    $("#pr-note").value = "";
    openModal("#pr-modal");
  }

  async function createPr(e) {
    e.preventDefault();
    const note = $("#pr-note").value;
    closeModals();
    setTab("conversation");
    try { await call("open_pr", S.current, note); } catch { /* toast shown */ }
  }

  async function menuAction(action) {
    $("#more-menu").hidden = true;
    const s = session();
    if (!s) return;
    if (action === "copy-branch") {
      if (!s.branch) return toast("The agent hasn't created its branch yet.", "error");
      await copyText(`git fetch origin ${s.branch} && git checkout ${s.branch}`);
      toast("Checkout command copied — works once the branch is pushed", "success");
    } else if (action === "rerun") {
      showNewTask(s.repo);
    } else if (action === "stop") {
      const ok = await confirmDialog({
        title: "Shut down this sandbox?",
        body: "Any changes that haven't been pushed to GitHub will be lost. The conversation stays in your list.",
        ok: "Shut down",
      });
      if (!ok) return;
      await call("stop_session", s.name);
      await refreshSessions();
      updateComposer();
      renderConversation();
    } else if (action === "delete") {
      const ok = await confirmDialog({
        title: "Remove this task?",
        body: "This removes it and its conversation from this Mac. It doesn't touch GitHub or shut down a running sandbox.",
        ok: "Remove",
      });
      if (!ok) return;
      await call("delete_session", s.name);
      delete S.detail[s.name];
      await refreshSessions();
      showNewTask();
    }
  }

  // ---------------------------------------------------------------- settings
  async function openSettings() {
    S.settings = await api().get_settings();
    $("#set-arn").value = S.settings.arn || "";
    $("#set-region").value = S.settings.region || "us-west-2";
    $("#conn-result").className = "conn-result";
    $("#conn-result").innerHTML = "";
    renderMotionSeg();
    openModal("#settings-modal");
    window.Factory?.accounts($("#set-accounts"));
    renderModelSetting();
    renderHistorySetting();
    // One command each for Claude Code and for Codex, both from the same call.
    const commands = api().factory_mcp_command();
    for (const [id, key] of [["#set-mcp", "command"], ["#set-codex", "codex"]]) {
      commands.then((r) => { $(id).textContent = r[key] || "Unavailable"; }).catch(() => { $(id).textContent = "Unavailable"; });
      $(`${id}-copy`).innerHTML = ICONS.copy;
      $(`${id}-copy`).onclick = async () => { await copyText($(id).textContent); toast("Copied. Paste it into Terminal.", "success"); };
    }
  }

  /** The Settings dialog's "Default model": the default for every project, changed in place. The picker is a
      button (#set-model) and, while it is open, a list the page draws itself (#set-model-list): the one the chat's
      and the setup wizard's model pickers have (pickList in assistant.js). That file loads after this one, so the
      list is made when Settings first shows the picker. It may open above the button, and it is in front of the
      dialog (styles.css). */
  const MS = { cur: null, models: [], saving: false, run: 0, list: null };
  const modelSettingList = () => (MS.list ||= window.Assistant.pickList({
    id: "set-model-list", label: "Default model", button: () => $("#set-model"),
    choices: modelSettingChoices, choose: chooseModelSetting, flip: true,
  }));

  /** What the picker offers, in the order it lists it: a saved id the list does not have, shown by its id; the
      Claude models as they come; the OpenAI ones (`provider: "openai"`) in a group of their own, and the Amazon
      Ergo ones (`provider: "amazon"`) in another after it. `rows` holds options ([value, label]) and groups of them
      ({ heading, options }), and `value` is the option that is chosen. */
  function modelSettingChoices() {
    const models = MS.models, saved = MS.cur?.model_id || "";
    const option = (m) => [m.id, `${m.name}${m.legacy ? " (legacy)" : ""}${m.scope === "global" ? " · global routing" : ""}`];
    const group = (heading, list) => (list.length ? [{ heading, options: list.map(option) }] : []);
    const rows = [
      ...(models.some((m) => m.id === saved) || !saved ? [] : [[saved, saved]]),
      ...models.filter((m) => m.provider !== "openai" && m.provider !== "amazon").map(option),
      ...group("OpenAI GPT", models.filter((m) => m.provider === "openai")),
      ...group("Amazon Ergo", models.filter((m) => m.provider === "amazon")),
    ];
    // With no model saved the first one listed is the one shown, as the first option of a <select> was.
    return { rows, value: saved || (rows[0]?.options?.[0] ?? rows[0])?.[0] || "" };
  }

  /** Draw the picker's button: what it says (the chosen model's label, unless `text` says otherwise) and whether
      it can be pressed. Disabled, it opens nothing. */
  function showModelSetting({ text = null, disabled = false } = {}) {
    const button = $("#set-model");
    if (!button.querySelector("svg")) button.insertAdjacentHTML("beforeend", window.Assistant.pickList.chevron);
    $("#set-model-value").textContent = text ?? modelSettingList().label();
    button.disabled = disabled;
  }

  /** Read the default model and the models there are, and draw the picker: "Loading…" meanwhile, "Unavailable"
      with the reason in the note if that fails, and disabled on a deployment that cannot take a change. */
  async function renderModelSetting() {
    const button = $("#set-model"), note = $("#set-model-note"), run = ++MS.run;
    button.onclick = () => modelSettingList().toggle();
    button.onkeydown = (e) => modelSettingList().buttonKey(e);
    MS.list?.close();   // the dialog was opened again under an open list
    MS.saving = false;
    showModelSetting({ text: "Loading…", disabled: true });
    note.textContent = "";
    let cur, listed;
    try { [cur, listed] = await Promise.all([api().factory_default_model(), api().setup_models()]); } catch (e) {
      if (run !== MS.run) return;
      showModelSetting({ text: "Unavailable", disabled: true });
      note.textContent = errMsg(e);
      return;
    }
    if (run !== MS.run) return;   // Settings was opened again meanwhile: that one draws the picker
    MS.cur = cur;
    MS.models = listed.models || [];
    showModelSetting({ disabled: !cur.live || !modelSettingChoices().rows.length });
    note.textContent = cur.live
      ? "Used by every project that doesn't set its own in its Configuration tab, and by Tasks. A change applies from the next run; nothing is redeployed."
      : "This deployment was made before the model could be changed here. Run setup and choose Update the deployment once; after that, a change here applies from the next run.";
  }

  /** An option of the picker's list was chosen, and the list has closed with the keyboard on the button. A model
      that is not the one already chosen is saved; one the Python side refuses leaves the saved one showing. */
  async function chooseModelSetting(value) {
    if (MS.saving || value === modelSettingChoices().value) return;
    const run = MS.run, button = $("#set-model");
    const name = modelSettingChoices().rows.flatMap((row) => row.options || [row]).find(([v]) => v === value)?.[1] ?? value;
    MS.saving = true;
    showModelSetting({ text: name, disabled: true });   // what was picked, as a <select> shows while it is saved
    let saved = null;
    try {
      saved = await call("factory_set_default_model", value);
      toast(`Agents now use ${name}, from their next run`, "success");
    } catch { /* shown */ }
    if (run !== MS.run) return;   // Settings was opened again meanwhile, and reads what is saved itself
    if (saved) MS.cur = saved;
    MS.saving = false;
    showModelSetting();
    // A disabled button gives its focus up: hand it back, unless the person has moved on meanwhile.
    if ([button, document.body].includes(document.activeElement)) button.focus();
  }

  /** The Settings dialog's "Chat history": after how many days without use a past conversation is deleted when the
      app starts. Nothing saved, or 0, is off and keeps them all. Changed in place; a save that is refused, here or by
      the Python side, puts the box and the number back to what is saved. */
  let historySaving = null;   // the save under way, if any: it and the form's Save rewrite the same config file, so that one waits for it
  function renderHistorySetting() {
    const on = $("#set-history-on"), days = $("#set-history-days");
    const saved = () => { const d = S.settings.assistant_history_days; return typeof d === "number" && d > 0 ? d : 0; };
    const show = () => {
      on.checked = saved() > 0;
      days.value = saved() || 90;
      on.disabled = false;
      days.disabled = !on.checked;
    };
    const save = async (n) => {
      const from = [on, days].find((el) => el === document.activeElement);
      on.disabled = days.disabled = true;
      try {
        n = await call("assistant_set_history_days", n);
        S.settings.assistant_history_days = n;
        toast(n ? `Past conversations are deleted after ${n} ${n === 1 ? "day" : "days"} without use` : "Past conversations are kept until you delete them", "success");
      } catch { /* shown */ }
      show();
      // A disabled control gives its focus up: hand it back, unless the person has moved on meanwhile.
      if (from && !from.disabled && [from, document.body].includes(document.activeElement)) from.focus();
    };
    const start = (n) => {
      const saving = historySaving = save(n).finally(() => { if (historySaving === saving) historySaving = null; });
    };
    // While it is on the number is a whole one from 1: an empty box or a 0 must not turn it off unasked.
    const saveDays = () => {
      const n = days.value.trim() === "" ? NaN : Number(days.value);
      if (on.checked && n === saved()) return show();   // nothing new, as when Enter has saved it and the box is then left
      if (Number.isInteger(n) && n >= 1 && n <= 3650) return start(n);
      toast("Give a number of days between 1 and 3650, or turn it off.", "error");
      show();
    };
    on.onchange = () => (on.checked ? saveDays() : start(0));
    days.onchange = saveDays;
    // Enter in a form's field presses the form's Save, and this field is not the form's to save: it saves the number, as leaving the box does.
    days.onkeydown = (e) => {
      if (e.key !== "Enter" || e.isComposing) return;
      e.preventDefault();
      saveDays();
    };
    show();
  }

  function renderMotionSeg() {
    const m = world?.mode() || "off";
    $$("#motion-seg button").forEach((b) => b.setAttribute("aria-checked", String(b.dataset.mode === m)));
  }

  async function setMotion(mode) {
    world?.setMode(mode);
    renderMotionSeg();
    try { await api().save_ui_pref("motion", mode); } catch { /* not critical */ }
  }

  function setConn(ok, label, title) {
    const c = $("#conn");
    c.className = `conn ${ok === true ? "ok" : ok === false ? "bad" : ""}`;
    $("#conn-label").textContent = label;
    c.title = title || "";
  }

  let connRetry = 0;   // the pending re-check while the runtime is settling
  async function checkConnection({ show } = {}) {
    const box = $("#conn-result");
    if (show) { box.className = "conn-result"; box.innerHTML = `<div class="loading" style="justify-content:flex-start"><span class="spinner"></span>Checking…</div>`; }
    try {
      const r = await api().check_connection();
      const rt = r.runtime;
      const ready = rt && rt.status === "READY";
      // Right after a deploy the runtime is still UPDATING for a little while. That isn't a fault
      // (no red dot), and it's looked at again until it settles instead of being left on screen.
      const settling = rt && /^(CREATING|UPDATING)$/.test(rt.status);
      setConn(ready ? true : settling ? null : false, ready ? `Runtime ${rt.platformVersion || ""}`.trim() : rt ? rt.status : "No runtime set", `AWS account ${r.account}`);
      clearTimeout(connRetry);
      if (settling) connRetry = setTimeout(() => checkConnection(), 5000);
      if (show) {
        box.className = `conn-result ${ready ? "ok" : ""}`;
        box.innerHTML = `<dl>
          <dt>AWS account</dt><dd>${esc(r.account)}</dd>
          <dt>Signed in as</dt><dd title="${esc(r.arn)}">${esc(r.arn.split(":").pop())}</dd>
          ${rt ? `<dt>Runtime</dt><dd>${esc(rt.status)} · platform ${esc(rt.platformVersion || "V1")} · version ${esc(rt.version)}</dd>` : "<dt>Runtime</dt><dd>Not set</dd>"}
        </dl>`;
      }
    } catch (e) {
      setConn(false, "Not connected", errMsg(e));
      if (show) { box.className = "conn-result bad"; box.textContent = errMsg(e); }
    }
  }

  async function saveSettings(e) {
    e.preventDefault();
    try {
      await historySaving;   // never rejects
      S.settings = await call("save_settings", $("#set-arn").value, $("#set-region").value);
      closeModals();
      toast("Settings saved", "success");
      checkConnection();
    } catch { /* toast shown */ }
  }

  // ---------------------------------------------------------------- wiring
  function autosize(ta) {
    ta.style.height = "auto";
    ta.style.height = `${Math.min(ta.scrollHeight, 220)}px`;
  }

  function wire() {
    $("#new-task-btn").onclick = () => showNewTask();
    $("#settings-btn").onclick = openSettings;
    $("#new-form").onsubmit = startTask;
    $("#task-input").addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) startTask(e); });
    $$(".chip").forEach((c) => (c.onclick = () => {
      $("#task-input").value = c.textContent;
      $("#task-input").focus();
      world?.charge(c.textContent.length / 240);
      world?.spark(c, "info", 20);
    }));
    const ti = $("#task-input");
    ti.addEventListener("input", () => world?.charge(ti.value.length / 240));
    ti.addEventListener("keydown", (e) => { if (!e.metaKey && !e.ctrlKey && e.key.length === 1) world?.kick(); });
    $("#motion-seg").onclick = (e) => { const b = e.target.closest("[data-mode]"); if (b) setMotion(b.dataset.mode); };
    // Clicking empty space sends a ripple.
    document.addEventListener("mousedown", (e) => {
      if (world && e.target.closest(".view-new, .main") && !e.target.closest("button, input, textarea, a, form, .chip, .view-session, .view-factory, .scene")) {
        world.shockwave(e.clientX, e.clientY);
      }
    });
    $("#search").oninput = (e) => { S.search = e.target.value; renderSidebar(); };

    $("#session-list").onclick = (e) => {
      const item = e.target.closest(".session-item");
      if (item) selectSession(item.dataset.name);
    };

    $$(".tab").forEach((t) => (t.onclick = () => setTab(t.dataset.tab)));
    $("#composer").onsubmit = sendMessage;
    const ci = $("#composer-input");
    ci.addEventListener("input", () => autosize(ci));
    ci.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); sendMessage(); }
    });

    $("#conversation").addEventListener("click", (e) => {
      const head = e.target.closest(".tool-head");
      if (head) {
        const tool = head.parentElement;
        tool.classList.toggle("open");
        tool.classList.contains("open") ? S.openTools.add(tool.dataset.key) : S.openTools.delete(tool.dataset.key);
        return;
      }
      if (e.target.closest("a[href]")) return;   // a link: the document's listener, below, has opened it
      const card = e.target.closest(".pv-card");
      if (card) {
        const pv = pvState();
        if (pv) pv.sel = card.dataset.shotId;
        setTab("preview");
        return;
      }
      const action = e.target.closest("[data-action]")?.dataset.action;
      if (action === "review") setTab("changes");
      if (action === "create-pr") openPrModal();
    });

    $("#changes-body").addEventListener("click", (e) => {
      const f = e.target.closest(".file-link[data-file]");
      if (f) {
        $$(".file-link").forEach((x) => x.classList.toggle("active", x === f));
        $(`#diff-file-${f.dataset.file}`)?.scrollIntoView({ block: "start" });
        return;
      }
      const action = e.target.closest("[data-action]")?.dataset.action;
      if (action === "refresh-diff") loadDiff();
      if (action === "view-pr") api().open_url(session().pr_url);
    });
    $("#refresh-diff").onclick = loadDiff;

    $("#term-form").onsubmit = (e) => { e.preventDefault(); runCommand(); };
    $("#term-stop").onclick = stopCommand;
    $("#term-clear").onclick = async () => {
      const d = S.detail[S.current];
      if (!d) return;
      await call("clear_runs", S.current);
      d.runs = (d.runs || []).filter((r) => r.status === "running");
      renderTerminal();
    };
    $("#term-output").addEventListener("click", (e) => {
      const b = e.target.closest("[data-cmd]");
      if (b && !$("#term-cmd").disabled) runCommand(b.dataset.cmd);
    });
    $("#term-cmd").addEventListener("keydown", (e) => {
      const d = S.detail[S.current];
      if (!d?.history?.length || (e.key !== "ArrowUp" && e.key !== "ArrowDown")) return;
      e.preventDefault();
      const h = d.history;
      if (d.histPos == null) d.histPos = h.length;
      d.histPos = Math.max(0, Math.min(h.length, d.histPos + (e.key === "ArrowUp" ? -1 : 1)));
      e.target.value = h[d.histPos] ?? "";
      e.target.setSelectionRange(e.target.value.length, e.target.value.length);
    });

    $("#pv-bar").onsubmit = (e) => { e.preventDefault(); capturePreview(); };
    $("#pv-viewport").onclick = (e) => {
      const b = e.target.closest("[data-vp]");
      if (!b) return;
      S.pvView.viewport = b.dataset.vp;
      renderPreview();
      capturePreview();
    };
    $("#pv-full").onchange = (e) => { S.pvView.full = e.target.checked; };
    $("#pv-more").onclick = (e) => { e.stopPropagation(); $("#pv-menu").hidden = !$("#pv-menu").hidden; };
    $("#tab-preview").addEventListener("click", (e) => {
      const thumb = e.target.closest(".pv-thumb");
      if (thumb) { pvState().sel = thumb.dataset.shotId; renderPreview(); return; }
      const b = e.target.closest("[data-pv]");
      if (b) previewAction(b.dataset.pv, b);
    });
    $("#tab-preview").addEventListener("submit", (e) => {
      if (e.target.id === "pv-start-form") { e.preventDefault(); startPreviewServer(); }
    });

    $("#create-pr-btn").onclick = openPrModal;
    $("#view-pr-btn").onclick = () => api().open_url(session().pr_url);
    $("#s-repo").onclick = () => { const s = session(); if (s?.repo) api().open_url(s.repo); };
    $("#pr-form").onsubmit = createPr;
    $("#settings-form").onsubmit = saveSettings;
    $("#open-setup").onclick = () => { closeModals(); window.Setup?.open(); };
    $("#test-conn").onclick = async () => {
      try { await call("save_settings", $("#set-arn").value, $("#set-region").value); } catch { return; }
      checkConnection({ show: true });
    };

    $("#more-btn").onclick = (e) => { e.stopPropagation(); $("#more-menu").hidden = !$("#more-menu").hidden; };
    $("#more-menu").onclick = (e) => { const b = e.target.closest("[data-action]"); if (b) menuAction(b.dataset.action); };
    $$('#ended-banner [data-action="rerun"]').forEach((b) => (b.onclick = () => menuAction("rerun")));
    document.addEventListener("click", (e) => { if (!e.target.closest(".menu-wrap")) { $("#more-menu").hidden = true; $("#pv-menu").hidden = true; } });
    // A press on a dialog's backdrop closes the dialog, unless it is the press that closes the open list of
    // Settings' model picker: that one closes the list only (pickList, on the way down), and the next the dialog.
    // The list is asked on the window, which hears the press before the list's own listener closes it.
    let listWasOpen = false;
    window.addEventListener("mousedown", () => { listWasOpen = !!MS.list?.isOpen(); }, true);
    $$(".modal").forEach((m) => m.addEventListener("mousedown", (e) => { if (e.target === m && !listWasOpen) closeModals(); }));
    $$("[data-close]").forEach((b) => b.addEventListener("click", closeModals));
    // Settings scrolls. The open list of its model picker follows the button while any of it shows (pickList
    // does that), and closes once the dialog has scrolled the button out of its view.
    const settingsCard = $("#settings-modal .modal-card");
    const listByButton = () => {
      if (!MS.list?.isOpen()) return;
      const at = $("#set-model").getBoundingClientRect(), box = settingsCard.getBoundingClientRect();
      if (at.bottom <= box.top || at.top >= box.bottom) MS.list.close();
    };
    settingsCard.addEventListener("scroll", listByButton);
    window.addEventListener("resize", listByButton);

    document.addEventListener("keydown", (e) => {
      const mod = e.metaKey || e.ctrlKey;
      if (window.Setup?.isOpen()) return;   // the wizard covers the app; its shortcuts stay off
      if (e.key === "Escape") {
        if (MS.list?.isOpen()) return void MS.list.close(true);   // the open list of Settings' model picker: close only it
        const modalOpen = $$(".modal").some((m) => !m.hidden);
        if (!$("#f-checks-modal").hidden) { $("#f-checks-modal").hidden = true; return; }   // it sits over the review; close only it
        closeModals(); $("#more-menu").hidden = true; $("#pv-menu").hidden = true;
        if (!modalOpen && S.mode === "factory") window.Factory?.escape();
        return;
      }
      if (S.mode === "factory" && window.Factory?.key(e, mod)) return;
      if (mod && e.key === ",") { e.preventDefault(); openSettings(); return; }
      if (mod && !e.shiftKey && e.key.toLowerCase() === "b") { e.preventDefault(); setSidebar(!document.body.classList.contains("side-collapsed")); return; }
      if (S.mode === "factory") return;   // the app is the Factory; the single-agent view's shortcuts stay off
      if (mod && e.key.toLowerCase() === "n") { e.preventDefault(); showNewTask(); }
      else if (mod && e.key === "1" && S.current) { e.preventDefault(); setTab("conversation"); }
      else if (mod && e.key === "2" && S.current) { e.preventDefault(); setTab("changes"); }
      else if (mod && e.key === "3" && S.current) { e.preventDefault(); setTab("terminal"); }
      else if (mod && e.key === "4" && S.current) { e.preventDefault(); setTab("preview"); }
      else if (e.ctrlKey && e.key.toLowerCase() === "c" && S.tab === "terminal" && session()?.exec_running
               && !window.getSelection().toString()) { e.preventDefault(); stopCommand(); }
    });
  }

  /** Collapse the sidebar to a narrow rail (project initials, settings) or bring it back. */
  function setSidebar(collapsed, remember = true) {
    document.body.classList.toggle("side-collapsed", collapsed);
    const toggle = $("#side-toggle");
    const label = collapsed ? "Expand sidebar" : "Collapse sidebar";
    toggle.setAttribute("aria-expanded", String(!collapsed));
    toggle.setAttribute("aria-label", label);
    toggle.title = `${label} (⌘B)`;
    $("#settings-btn").title = collapsed ? "Settings (⌘,)" : "";
    if (remember) api().save_ui_pref("sidebar", collapsed ? "collapsed" : "open").catch(() => { /* not critical */ });
  }

  async function boot() {
    wire();
    $("#side-toggle").onclick = () => setSidebar(!document.body.classList.contains("side-collapsed"));
    S.settings = await api().get_settings();
    if (S.settings.ui?.sidebar === "collapsed") setSidebar(true, false);
    if (world && S.settings.ui?.motion) world.setMode(S.settings.ui.motion);
    await refreshSessions();
    // The whole app is the Factory: projects, their boards, and the agents working them. factory.js loads after this file.
    if (window.Factory) setMode("factory"); else window.addEventListener("load", () => setMode("factory"));
    // First run: walk through AWS account, GitHub token, deploy. setup.js loads after this file.
    if (!S.settings.arn) { if (window.Setup) window.Setup.open(); else window.addEventListener("load", () => window.Setup?.open()); }
    else checkConnection();
    // Keep relative times and idle/ended states fresh.
    setInterval(async () => {
      if (S.mode === "tasks") window.Factory?.peek();
      const before = session()?.status;
      await refreshSessions();
      if (S.current && session()?.status !== before) { updateComposer(); renderConversation(); }
    }, 30000);
  }

  // A link to a web page opens in the person's browser, never in the app's window, which has no back button and
  // no address bar to return from another page with. This is the one place links are opened from, for every view
  // there is and any added later: it hears the click on its way down, before a view's own listener could stop it.
  document.addEventListener("click", (e) => {
    const link = e.target.closest?.("a[href]");
    if (!link || !/^https?:$/.test(link.protocol)) return;
    e.preventDefault();
    window.pywebview?.api?.open_url(link.href);   // nothing to open it with before the bridge is there; the window stays put all the same
  }, true);

  // Shared with factory.js.
  window.CA = { S, $, $$, esc, api, call, toast, errMsg, copyText, timeAgo, repoShort, fmtNum, ICONS, world,
                confirmDialog, openModal, closeModals, setMode, autosize, parseDiff,
                reloadSettings: async () => { S.settings = await api().get_settings(); await checkConnection(); } };

  if (window.pywebview?.api) boot();
  else window.addEventListener("pywebviewready", boot, { once: true });
})();
