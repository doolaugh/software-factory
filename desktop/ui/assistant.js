// The Factory's Assistant tab: a chat about one project's code, answered by a
// Bedrock model in the user's own account (desktop/assistant_api.py). The model
// can check the repo out on this Mac, read it, and run commands the user approves.
(() => {
  "use strict";

  const { $, esc, api, call, toast, errMsg, ICONS, autosize } = window.CA;

  const TOOL = {
    factory_items: { label: "Read the board", icon: "tool" },
    factory_item: { label: "Read item", icon: "tool" },
    checkout: { label: "Checked out", icon: "pr" },
    list_files: { label: "Listed", icon: "folder" },
    read_file: { label: "Read", icon: "file" },
    search: { label: "Searched for", icon: "file" },
    run_command: { label: "Ran", icon: "terminal" },
    process_output: { label: "Checked output of", icon: "terminal" },
    stop_process: { label: "Stopped", icon: "terminal" },
    open_url: { label: "Opened", icon: "globe" },
    create_issue: { label: "Filed issue", icon: "pr" },
    tell_agent: { label: "Sent to the agent", icon: "pr" },
    request_changes: { label: "Sent back to the agent", icon: "pr" },   // older conversations
    write_file: { label: "Wrote", icon: "file" },
    edit_file: { label: "Edited", icon: "file" },
    push: { label: "Pushed", icon: "pr" },
  };

  const A = {
    project: null, item: "",   // item: the work item this chat is about, or "" for the project's chat
    shown: false, info: null, given: null,
    events: [], v: 0, running: false, timer: null,
    open: new Set(),      // expanded tool rows
    answered: new Set(),  // approvals already clicked
    models: null,         // assistant_models(): { models, error }, the list a project's model picker offers
    model: null,          // the assistant's own model id, "" while it follows the default; null until the chat has opened
    defaultModel: "",     // what it uses with none chosen: the agents' model
    customModel: false,   // "Other model id…" chosen: a text box sits next to the list
    suggestions: null,
    drafts: {},           // chat -> unsent text
  };
  const chatKey = (project = A.project, item = A.item) => `${project}#${item || ""}`;

  const byId = (id) => A.events.findIndex((e) => e.id === id);

  function merge(update) {
    for (const e of update.events) {
      const at = byId(e.id);
      if (at >= 0) A.events[at] = e; else A.events.push(e);
    }
    A.v = update.v;
    A.running = update.running;
  }

  // ---------------------------------------------------------------- render
  function toolHtml(e) {
    const def = TOOL[e.name] || { label: e.name, icon: "tool" };
    const state = e.state === "running" ? '<span class="tool-state"><span class="spinner"></span></span>'
      : e.state === "done" ? `<span class="tool-state ok" title="Succeeded">${ICONS.check}</span>`
      : e.state === "declined" ? '<span class="tool-state as-declined">not run</span>'
      : e.state === "stopped" ? '<span class="tool-state as-declined">stopped</span>'
      : `<span class="tool-state fail" title="Failed">${ICONS.x}</span>`;
    return `
      <div class="tool${A.open.has(e.id) ? " open" : ""}" data-tool="${e.id}">
        <button class="tool-head" type="button">
          <span class="tool-icon">${ICONS[def.icon] || ICONS.tool}</span>
          <span class="tool-name">${esc(e.state === "running" && e.name === "run_command" ? "Running" : def.label)}</span>
          <span class="tool-summary">${esc(e.summary || "")}</span>
          ${state}${ICONS.chev}
        </button>
        <div class="tool-body">
          ${e.output ? `<pre class="${e.state === "failed" ? "fail" : ""}">${esc(e.output)}</pre>` : '<div class="muted">No output yet.</div>'}
        </div>
      </div>`;
  }

  /** A step waiting for the person's OK. The backend says what to show (e.ask). */
  function approvalHtml(e) {
    const sent = A.answered.has(e.id);
    const ask = e.ask || { title: "Allow this?", code: e.summary, ok: "Allow", no: "Don't" };
    const off = sent ? "disabled" : "";
    return `
      <div class="turn"><div class="as-approve">
        <b>${esc(ask.title)}</b>
        ${ask.heading || ask.markdown ? `<div class="as-issue">${ask.heading ? `<strong>${esc(ask.heading)}</strong>` : ""}${ask.markdown ? `<div class="md">${window.renderMarkdown(ask.markdown)}</div>` : ""}</div>` : ""}
        ${ask.code ? `<pre>${esc(ask.code)}</pre>` : ""}
        ${ask.note ? `<span class="muted">${esc(ask.note)}</span>` : ""}
        <div class="f-row-actions">
          <button class="btn btn-primary btn-sm" data-approve="once" data-id="${e.id}" ${off}>${esc(ask.ok || "Allow")}</button>
          ${ask.always ? `<button class="btn btn-secondary btn-sm" data-approve="always" data-id="${e.id}" ${off}>Run everything in this chat</button>` : ""}
          <button class="btn btn-ghost btn-sm" data-approve="deny" data-id="${e.id}" ${off}>${esc(ask.no || "Don't")}</button>
        </div>
      </div></div>`;
  }

  function emptyHtml() {
    const chips = (A.suggestions || []).map((s) => `<button class="chip" data-suggest="${esc(s)}">${esc(s)}</button>`).join("");
    return `
      <div class="as-empty">
        <h3>${A.item ? "Ask about this item" : "Ask about this project"}</h3>
        <p>${A.item
          ? "This chat already knows the issue, its branch and its pull request. Ask about the code, or ask for a change: changes go to an agent in a cloud sandbox, which runs the checks and updates the pull request. It can also run the code on this Mac so you can try it. Anything that runs here or goes to an agent waits for your OK."
          : "Ask about the code and what the agents built, or describe work and it files it for them. Code is only changed by agents in cloud sandboxes; this Mac is for reading and trying things out. Commands and new work wait for your OK."}</p>
        <div class="as-chips">${chips}</div>
      </div>`;
  }

  function convoHtml() {
    if (!A.events.length) return emptyHtml();
    let html = "";
    let tools = [];
    const flush = () => { if (tools.length) { html += `<div class="turn"><div class="tools">${tools.join("")}</div></div>`; tools = []; } };
    for (const e of A.events) {
      if (e.type === "tool" && e.state !== "pending") { tools.push(toolHtml(e)); continue; }
      flush();
      if (e.type === "tool") html += approvalHtml(e);
      else if (e.type === "user") html += `<div class="turn"><div class="msg-user">${esc(e.text)}</div></div>`;
      else if (e.type === "text") html += `<div class="turn msg-agent"><div class="md">${window.renderMarkdown(e.text)}</div></div>`;
      else if (e.type === "error") html += `<div class="turn"><div class="dr-note bad">${esc(e.text)}</div></div>`;
      else html += `<div class="turn"><div class="as-note">${esc(e.text)}</div></div>`;
    }
    flush();
    const last = A.events[A.events.length - 1];
    const waiting = last.type === "tool" && last.state === "pending";
    if (A.running && !waiting && last.type !== "text") html += '<div class="turn"><span class="orbit-loader"><i></i><i></i><i></i></span></div>';
    return html;
  }

  function renderConvo(force = false) {
    const el = $("#as-convo");
    if (!el) return;
    const html = convoHtml();
    if (!force && el.dataset.sig === String(html.length) + ":" + A.v) return;
    const pinned = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
    el.dataset.sig = String(html.length) + ":" + A.v;
    el.innerHTML = html;
    if (pinned || force) el.scrollTop = el.scrollHeight;
    const send = $("#as-send");
    if (send) { send.textContent = A.running ? "Stop" : "Send"; send.className = `btn btn-sm ${A.running ? "btn-secondary" : "btn-primary"}`; }
    const ws = $("#as-ws");
    if (ws && A.info) ws.hidden = !A.info.checked_out;
  }

  // ---------------------------------------------------------------- model
  /** Fill in the model picker: the same list and labels as a project's (modelFieldHtml in factory.js).
      With `keep`, an id being typed in the "Other model id…" box is left alone. */
  function renderModel(keep = false) {
    const box = $("#as-model-box");
    if (!box || A.model === null) return;
    const M = A.models;
    const list = M?.models || [];
    const selected = A.model;   // "" is the default model
    const name = (id) => list.find((m) => m.id === id)?.name || id;
    // A saved id the list doesn't have is shown in the "Other model id…" box, not dropped.
    const custom = A.customModel || (!!selected && !!M && !list.some((m) => m.id === selected));
    const option = (value, label) => `<option value="${esc(value)}" ${!custom && value === selected ? "selected" : ""}>${esc(label)}</option>`;
    $("#as-model").innerHTML = `
      ${option("", A.defaultModel ? `Default model (${name(A.defaultModel)})` : "Default model")}
      ${list.map((m) => option(m.id, `${m.name}${m.legacy ? " (legacy)" : ""}${m.scope === "global" ? " · global routing" : ""}`)).join("")}
      ${!M && selected ? option(selected, selected) : ""}
      <option value="__other" ${custom ? "selected" : ""}>Other model id…</option>`;
    const input = $("#as-model-id");
    if (!keep || input.hidden) input.value = selected;
    input.hidden = !custom;
    const note = $("#as-model-note");
    note.hidden = !M?.error;
    note.title = M?.error || "";
    box.hidden = false;
  }

  /** The list or the "Other model id…" box changed: save the choice, or put the saved one back if it is refused. */
  async function modelChanged(target) {
    if (target.id === "as-model" && target.value === "__other") {
      A.customModel = true;
      renderModel();
      return void $("#as-model-id")?.focus();
    }
    const value = target.value.trim();
    A.customModel = false;
    if (value || target.id === "as-model") {   // an emptied box is not a choice: "Default model" is in the list
      try {
        const used = await call("assistant_set_model", value);
        A.model = value ? used : "";
        if (A.info) A.info.model_id = used;
        toast("Model updated", "success");
      } catch { /* call() has said why */ }
    }
    renderModel();
  }

  function skeleton(el) {
    el.innerHTML = `
      <div class="as">
        <div class="as-bar${A.item ? " compact" : ""}">
          ${A.item ? "" : `<div class="as-model" id="as-model-box" title="The Bedrock model that answers, called in your AWS account" hidden>
            <label for="as-model">Model</label>
            <select id="as-model"></select>
            <input id="as-model-id" class="code" placeholder="us.anthropic.claude-sonnet-5-5" spellcheck="false" autocomplete="off" aria-label="Model id" title="Any Bedrock model id or inference profile your account can call" hidden>
            <span class="as-model-note" id="as-model-note" hidden>Couldn't load the model list</span>
          </div>`}
          <button class="meta-link" id="as-ws" hidden title="Show the local checkout in Finder"></button>
          <span class="spacer"></span>
          <button class="btn btn-ghost btn-sm" id="as-reset">New chat</button>
        </div>
        <div class="conversation" id="as-convo"><div class="loading"><span class="spinner"></span>Loading…</div></div>
        <form class="composer" id="as-form">
          <textarea id="as-input" rows="1" placeholder="${A.item ? "Ask about this item, or ask for a fix…" : "Ask about the code, or ask to run it locally…"}"></textarea>
          <div class="composer-bar">
            <span class="hint">↩ to send · ⇧↩ for a new line</span>
            <button type="submit" class="btn btn-primary btn-sm" id="as-send">Send</button>
          </div>
        </form>
      </div>`;
    const input = $("#as-input");
    input.value = A.drafts[chatKey()] || "";
    input.addEventListener("input", () => { A.drafts[chatKey()] = input.value; autosize(input); });
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); submit(); }
    });
    $("#as-form").addEventListener("submit", (e) => { e.preventDefault(); submit(); });
    $("#as-model-box")?.addEventListener("change", (e) => modelChanged(e.target));
    renderModel();
    $("#as-ws").onclick = () => call("assistant_reveal", A.project).catch(() => {});
    $("#as-reset").onclick = reset;
    $("#as-convo").addEventListener("click", (e) => {
      const approve = e.target.closest("[data-approve]");
      if (approve) {
        A.answered.add(approve.dataset.id);
        renderConvo(true);
        return void api().assistant_approve(A.project, approve.dataset.id, approve.dataset.approve, A.item).then(poll);
      }
      const suggest = e.target.closest("[data-suggest]");
      if (suggest) { input.value = suggest.dataset.suggest; submit(); return; }
      const head = e.target.closest(".tool-head");
      if (head) {
        const id = head.parentElement.dataset.tool;
        if (A.open.has(id)) A.open.delete(id); else A.open.add(id);
        head.parentElement.classList.toggle("open");
      }
    });
    autosize(input);
    setTimeout(() => input.focus(), 50);
  }

  // ---------------------------------------------------------------- flow
  async function poll() {
    if (!A.shown || !A.project) return;
    const key = chatKey();
    let update;
    try { update = await api().assistant_poll(A.project, A.v, A.item); } catch { return; }
    if (key !== chatKey()) return;
    const was = A.running;
    merge(update);
    if (update.events.length || was !== A.running) {
      if (was && !A.running) refreshInfo();
      renderConvo();
    }
    schedule();
  }

  function schedule() {
    clearTimeout(A.timer);
    if (A.shown && A.running) A.timer = setTimeout(poll, 400);
  }

  async function refreshInfo() {
    try {
      const info = await api().assistant_open(A.project, A.item);
      A.info = { ...A.info, workspace: info.workspace, checked_out: info.checked_out };
      const ws = $("#as-ws");
      if (ws) { ws.hidden = !info.checked_out; ws.textContent = info.workspace; }
    } catch { /* cosmetic */ }
  }

  async function submit() {
    const input = $("#as-input");
    if (A.running) { await api().assistant_stop(A.project, A.item); return void poll(); }
    const text = input.value.trim();
    if (!text) return;
    let update;
    try { update = await call("assistant_send", A.project, text, A.item); } catch { return; }
    input.value = ""; A.drafts[chatKey()] = ""; autosize(input);
    A.events = []; A.v = 0;
    merge(update);
    renderConvo(true);
    schedule();
  }

  async function reset() {
    if (!A.events.length) return;
    if (!(await window.CA.confirmDialog({ title: "Start a new chat?", body: "This clears the conversation and stops anything the assistant left running. The local checkout stays.", ok: "New chat" }))) return;
    try { await call("assistant_reset", A.project, A.item); } catch { return; }
    A.events = []; A.v = 0; A.running = false; A.open.clear(); A.answered.clear();
    renderConvo(true);
  }

  async function loadSuggestions(project) {
    if (A.given) { A.suggestions = A.given; if (!A.events.length) renderConvo(true); return; }
    const list = [];
    try {
      const board = await api().factory_board(project);
      const pr = board.items.filter((i) => i.pr_number).sort((a, b) => (b.updated_at || 0) - (a.updated_at || 0))[0];
      if (pr) {
        list.push(`Check out pull request #${pr.pr_number} and run it locally so I can try it`);
        list.push(`Walk me through what pull request #${pr.pr_number} changed`);
      }
    } catch { /* suggestions are optional */ }
    list.push("Explain how this codebase is organised", "Suggest three improvements and file the best one as an issue");
    if (project !== A.project || A.item) return;
    A.suggestions = list.slice(0, 4);
    if (!A.events.length) renderConvo(true);
  }

  async function loadModels() {
    if (A.models && !A.models.error) return;   // a list that failed to load is tried again
    try { A.models = await api().assistant_models(); } catch (e) { A.models = { models: [], error: errMsg(e) }; }
    renderModel(true);
  }

  /** Show a chat inside `el`: the project's, or with opts.item the one about that work item. */
  async function show(project, el, opts = {}) {
    const item = String(opts.item || "");
    if (chatKey(project, item) !== chatKey()) { A.events = []; A.v = 0; A.running = false; A.info = null; A.suggestions = null; A.open.clear(); A.answered.clear(); }
    A.project = project;
    A.item = item;
    A.given = opts.suggestions || null;
    A.shown = true;
    A.customModel = false;
    const key = chatKey();
    skeleton(el);
    let info;
    try { info = await api().assistant_open(project, item); } catch (e) {
      if (key === chatKey() && $("#as-convo")) $("#as-convo").innerHTML = `<div class="turn"><div class="dr-note bad">${esc(errMsg(e))}</div></div>`;
      return;
    }
    if (key !== chatKey() || !A.shown) return;
    A.info = info;
    A.events = []; A.v = 0;
    merge(info);
    A.model = info.assistant_model_id || "";
    A.defaultModel = info.default_model_id || "";
    renderModel();
    $("#as-ws").textContent = info.workspace;
    renderConvo(true);
    schedule();
    if (!item) loadModels();
    loadSuggestions(project);
  }

  function hide() { A.shown = false; clearTimeout(A.timer); }

  /** Put text in the composer, e.g. from an item's "Ask the assistant" button. */
  function prefill(project, text, item = "") {
    A.drafts[chatKey(project, item)] = text;
    const input = $("#as-input");
    if (input && A.shown && chatKey(project, item) === chatKey()) { input.value = text; autosize(input); input.focus(); }
  }

  window.Assistant = { show, hide, prefill };
})();
